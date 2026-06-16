"""Fetch EMU user emails via SCIM API."""

import logging
from typing import Optional
from tqdm import tqdm

from .client import GitHubClient

log = logging.getLogger(__name__)

SCIM_API = "https://api.github.com/scim/v2/enterprises"


def fetch_scim_users(client: GitHubClient, enterprise: str) -> dict[str, str]:
    """
    Return a mapping of GitHub login (lowercase) -> primary email address
    by listing all SCIM users for the enterprise.

    Requires a classic PAT with `scim:enterprise` scope.
    GitHub App tokens do not support SCIM – the call will fail gracefully.
    """
    log.info("Fetching SCIM user emails for enterprise '%s'...", enterprise)
    url = f"{SCIM_API}/{enterprise}/Users"
    all_users: list[dict] = []
    start_index = 1
    page_size = 100

    with tqdm(desc="SCIM users", unit="users", leave=False) as pbar:
        while True:
            resp = client.get(url, params={"startIndex": start_index, "count": page_size})
            if resp.status_code == 403 or resp.status_code == 401:
                log.warning(
                    "SCIM access denied (status=%d). "
                    "Email addresses will be empty. "
                    "Ensure your token has the 'scim:enterprise' scope on a classic PAT.",
                    resp.status_code,
                )
                return {}
            if resp.status_code == 404:
                log.warning(
                    "SCIM endpoint not found for '%s'. "
                    "This enterprise may not be EMU or SCIM may be disabled.",
                    enterprise,
                )
                return {}
            if not resp.ok:
                log.error("SCIM request failed: %d %s", resp.status_code, resp.text[:200])
                return {}

            data = resp.json()
            resources = data.get("Resources", [])
            total = data.get("totalResults", 0)
            all_users.extend(resources)
            pbar.total = total
            pbar.update(len(resources))

            if len(all_users) >= total or not resources:
                break
            start_index += page_size

    log.info("  -> Retrieved %d SCIM user(s)", len(all_users))
    return _extract_emails(all_users)


def _extract_emails(users: list[dict]) -> dict[str, str]:
    """Build login -> email map from SCIM user objects."""
    result: dict[str, str] = {}
    for user in users:
        login = user.get("userName", "").lower()
        if not login:
            continue
        email = _primary_email(user.get("emails", []))
        if email:
            result[login] = email
    return result


def _primary_email(emails: list[dict]) -> Optional[str]:
    """Return the primary email, or the first email if none is marked primary."""
    if not emails:
        return None
    for e in emails:
        if e.get("primary") and e.get("value"):
            return e["value"]
    # Fallback: first email with a value
    for e in emails:
        if e.get("value"):
            return e["value"]
    return None
