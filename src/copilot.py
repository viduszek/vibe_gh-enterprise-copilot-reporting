"""Fetch GitHub Copilot seat assignments for an enterprise."""

import logging
from typing import Any
from tqdm import tqdm

from .client import GitHubClient

log = logging.getLogger(__name__)


def fetch_copilot_seats(client: GitHubClient, enterprise: str) -> list[dict[str, Any]]:
    """
    Return all Copilot seat assignments for the enterprise.

    Each record contains at minimum:
      login, created_at, last_activity_at, plan_type
    """
    log.info("Fetching Copilot seat assignments for enterprise '%s'...", enterprise)
    url = f"/enterprises/{enterprise}/copilot/billing/seats"
    raw = client.paginate(url, key="seats")
    log.info("  -> %d seat(s) retrieved", len(raw))

    seats = []
    for item in tqdm(raw, desc="Parsing seats", unit="seat", leave=False):
        assignee = item.get("assignee", {})
        plan = item.get("plan_type", "").lower()  # "business" or "enterprise"
        seats.append(
            {
                "login": assignee.get("login", ""),
                "created_at": item.get("created_at"),        # ISO8601 string
                "last_activity_at": item.get("last_activity_at"),  # ISO8601 string or None
                "plan_type": plan,
                "pending_cancellation_date": item.get("pending_cancellation_date"),
                "assigning_team": (item.get("assigning_team") or {}).get("slug"),
            }
        )

    log.info("  -> Parsed %d seats (plan breakdown: %s)", len(seats), _plan_counts(seats))
    return seats


def _plan_counts(seats: list[dict]) -> str:
    counts: dict[str, int] = {}
    for s in seats:
        p = s.get("plan_type") or "unknown"
        counts[p] = counts.get(p, 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
