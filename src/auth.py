"""Authentication for GitHub API: Personal Access Token or GitHub App."""

import os
import time
import logging
from typing import Optional
import jwt
import requests

log = logging.getLogger(__name__)


class AuthError(Exception):
    pass


class PATAuth:
    """Bearer-token auth using a Personal Access Token."""

    def __init__(self, token: str):
        if not token:
            raise AuthError("PAT token is empty")
        self._token = token

    def get_headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}

    def __repr__(self):
        return f"PATAuth(token=***{self._token[-4:]})"


class GitHubAppAuth:
    """GitHub App installation token auth. Tokens are cached and auto-refreshed."""

    TOKEN_EXPIRY_MARGIN = 60  # seconds before expiry to refresh

    def __init__(self, app_id: str, private_key_pem: str, installation_id: str):
        self._app_id = app_id
        self._private_key = private_key_pem.strip()
        self._installation_id = installation_id
        self._token: Optional[str] = None
        self._token_expires_at: float = 0

    def _generate_jwt(self) -> str:
        now = int(time.time())
        payload = {
            "iat": now - 60,  # issued slightly in the past to handle clock skew
            "exp": now + 600,  # 10-minute JWT
            "iss": self._app_id,
        }
        return jwt.encode(payload, self._private_key, algorithm="RS256")

    def _fetch_installation_token(self) -> tuple[str, float]:
        app_jwt = self._generate_jwt()
        url = f"https://api.github.com/app/installations/{self._installation_id}/access_tokens"
        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        resp = requests.post(url, headers=headers, timeout=30)
        if resp.status_code != 201:
            raise AuthError(f"Failed to get installation token: {resp.status_code} {resp.text}")
        data = resp.json()
        token = data["token"]
        # expires_at is ISO8601 string like "2024-01-01T12:00:00Z"
        from datetime import datetime, timezone
        expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        expires_ts = expires_at.timestamp()
        return token, expires_ts

    def get_headers(self) -> dict:
        now = time.time()
        if not self._token or now >= (self._token_expires_at - self.TOKEN_EXPIRY_MARGIN):
            log.debug("Refreshing GitHub App installation token...")
            self._token, self._token_expires_at = self._fetch_installation_token()
            log.debug("Installation token acquired (expires in ~%.0fs)", self._token_expires_at - now)
        return {"Authorization": f"Bearer {self._token}"}

    def __repr__(self):
        return f"GitHubAppAuth(app_id={self._app_id}, installation_id={self._installation_id})"


def create_auth(auth_type: str, config: dict) -> "PATAuth | GitHubAppAuth":
    """Build an auth object from config. Reads secrets from environment variables."""
    auth_type = auth_type or config.get("auth_type", "pat")

    if auth_type == "pat":
        pat_cfg = config.get("pat", {})
        env_var = pat_cfg.get("env_var", "GH_ENTERPRISE_PAT")
        token = os.environ.get(env_var, "")
        if not token:
            raise AuthError(
                f"PAT not found. Set the '{env_var}' environment variable "
                "(see config.yaml: auth.pat.env_var)."
            )
        log.debug("Using PAT auth from env var %s", env_var)
        return PATAuth(token)

    elif auth_type == "github-app":
        app_cfg = config.get("github_app", {})
        app_id = os.environ.get(app_cfg.get("app_id_env", "GH_APP_ID"), "")
        private_key = os.environ.get(app_cfg.get("private_key_env", "GH_APP_PRIVATE_KEY"), "")
        installation_id = os.environ.get(
            app_cfg.get("installation_id_env", "GH_APP_INSTALLATION_ID"), ""
        )
        if not (app_id and private_key and installation_id):
            missing = [
                name
                for name, val in [
                    (app_cfg.get("app_id_env", "GH_APP_ID"), app_id),
                    (app_cfg.get("private_key_env", "GH_APP_PRIVATE_KEY"), private_key),
                    (app_cfg.get("installation_id_env", "GH_APP_INSTALLATION_ID"), installation_id),
                ]
                if not val
            ]
            raise AuthError(f"GitHub App auth: missing env vars: {missing}")
        log.debug("Using GitHub App auth (app_id=%s)", app_id)
        return GitHubAppAuth(app_id, private_key, installation_id)

    else:
        raise AuthError(f"Unknown auth_type: '{auth_type}'. Use 'pat' or 'github-app'.")
