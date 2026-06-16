"""GitHub API HTTP client with rate-limit tracking, retries, and request counting."""

import logging
import time
from typing import Any, Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
API_VERSION = "2022-11-28"


class RateLimitExceeded(Exception):
    def __init__(self, reset_at: float):
        self.reset_at = reset_at
        super().__init__(f"Rate limit exceeded. Resets at {time.strftime('%H:%M:%S', time.localtime(reset_at))}")


class GitHubClient:
    """Thin wrapper around requests with automatic pagination, retries, and call counting."""

    def __init__(self, auth, config: dict):
        self._auth = auth
        self._config = config
        self.request_count = 0
        self._session = self._build_session()

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=5,
            backoff_factor=2,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "POST"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        return session

    def _base_headers(self) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        headers.update(self._auth.get_headers())
        return headers

    def _handle_rate_limit(self, response: requests.Response):
        remaining = int(response.headers.get("x-ratelimit-remaining", 1))
        reset_at = float(response.headers.get("x-ratelimit-reset", 0))
        if response.status_code == 429 or (response.status_code == 403 and remaining == 0):
            wait = max(0, reset_at - time.time()) + 5
            log.warning("Rate limit hit. Waiting %.0fs until reset...", wait)
            time.sleep(wait)
            raise RateLimitExceeded(reset_at)
        if remaining < 50:
            log.warning("Rate limit low: %d requests remaining", remaining)

    def get(self, url: str, params: Optional[dict] = None, **kwargs) -> requests.Response:
        if not url.startswith("http"):
            url = f"{GITHUB_API}{url}"
        for attempt in range(3):
            self.request_count += 1
            log.debug("[API call #%d] GET %s params=%s", self.request_count, url, params)
            resp = self._session.get(url, headers=self._base_headers(), params=params, timeout=60, **kwargs)
            try:
                self._handle_rate_limit(resp)
            except RateLimitExceeded:
                if attempt < 2:
                    continue
                raise
            return resp
        raise RuntimeError("Exceeded retry attempts for rate limit")

    def post(self, url: str, json: Optional[dict] = None, **kwargs) -> requests.Response:
        if not url.startswith("http"):
            url = f"{GITHUB_API}{url}"
        for attempt in range(3):
            self.request_count += 1
            log.debug("[API call #%d] POST %s", self.request_count, url)
            resp = self._session.post(url, headers=self._base_headers(), json=json, timeout=60, **kwargs)
            try:
                self._handle_rate_limit(resp)
            except RateLimitExceeded:
                if attempt < 2:
                    continue
                raise
            return resp
        raise RuntimeError("Exceeded retry attempts for rate limit")

    def paginate(self, url: str, params: Optional[dict] = None, key: Optional[str] = None) -> list:
        """Collect all pages from a paginated endpoint."""
        results = []
        params = dict(params or {})
        params.setdefault("per_page", 100)
        page = 1
        while True:
            params["page"] = page
            resp = self.get(url, params=params)
            if not resp.ok:
                log.error("GET %s -> %d: %s", url, resp.status_code, resp.text[:300])
                resp.raise_for_status()
            data = resp.json()
            items = data[key] if key and isinstance(data, dict) else data
            if not items:
                break
            results.extend(items)
            # Check Link header for next page
            link_header = resp.headers.get("Link", "")
            if 'rel="next"' not in link_header:
                break
            page += 1
        return results

    def get_json(self, url: str, params: Optional[dict] = None) -> Any:
        resp = self.get(url, params=params)
        if not resp.ok:
            log.error("GET %s -> %d: %s", url, resp.status_code, resp.text[:300])
            resp.raise_for_status()
        return resp.json()

    def get_rate_limit(self) -> dict:
        """Fetch current rate limit status (does not count against the limit)."""
        resp = self._session.get(
            f"{GITHUB_API}/rate_limit",
            headers=self._base_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    def download(self, url: str) -> bytes:
        """Download raw bytes from a URL (e.g. a report file)."""
        self.request_count += 1
        log.debug("[API call #%d] DOWNLOAD %s", self.request_count, url)
        resp = self._session.get(url, headers=self._auth.get_headers(), timeout=120, stream=True)
        resp.raise_for_status()
        return resp.content
