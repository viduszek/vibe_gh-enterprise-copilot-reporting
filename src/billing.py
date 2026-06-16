"""
Fetch AI Credit (AIC) usage data via GitHub's enterprise billing usage reports.

Strategy:
  1. POST to create an 'ai_credit' usage report for the requested date range.
  2. Poll until the report is ready (state == 'completed').
  3. Download the CSV and parse per-user totals.
  4. Optionally fetch a per-user budget override via the budget API.

The CSV report is the most API-call-efficient approach for enterprise-wide data.
"""

import csv
import io
import logging
import time
from datetime import date
from typing import Any, Optional
from tqdm import tqdm

from .client import GitHubClient

log = logging.getLogger(__name__)

# Maximum wait time for a report to be generated
REPORT_POLL_TIMEOUT = 600   # seconds
REPORT_POLL_INTERVAL = 10   # seconds


def fetch_aic_usage(
    client: GitHubClient,
    enterprise: str,
    start_date: date,
    end_date: date,
) -> dict[str, dict[str, float]]:
    """
    Fetch AI Credit usage for all users in the enterprise for the given date range.

    Returns a dict keyed by lowercase GitHub login:
      {
        "username": {
          "gross_charge": float,   # USD
          "net_charge": float,     # USD
          "gross_quantity": float, # AIC units consumed
        }
      }
    """
    log.info(
        "Fetching AIC usage report for enterprise '%s' (%s -> %s)...",
        enterprise, start_date, end_date,
    )

    # Create the report
    report_id = _create_report(client, enterprise, start_date, end_date)
    if not report_id:
        log.warning("Could not create AIC report – billing data will be empty.")
        return {}

    # Poll until done
    download_url = _wait_for_report(client, enterprise, report_id)
    if not download_url:
        log.warning("AIC report did not complete in time – billing data will be empty.")
        return {}

    # Download and parse
    log.info("  -> Downloading AIC usage CSV...")
    raw_bytes = client.download(download_url)
    usage = _parse_csv(raw_bytes)
    log.info("  -> Parsed AIC usage for %d user(s)", len(usage))
    return usage


def _create_report(
    client: GitHubClient, enterprise: str, start_date: date, end_date: date
) -> Optional[str]:
    url = f"/enterprises/{enterprise}/settings/billing/usage_reports"
    payload = {
        "report_type": "ai_credit",
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }
    resp = client.post(url, json=payload)
    if resp.status_code == 202:
        report_id = resp.json().get("id") or resp.json().get("report_id")
        log.debug("  Report creation queued. id=%s", report_id)
        return str(report_id) if report_id else None
    elif resp.status_code == 404:
        log.warning(
            "Usage reports endpoint not found for enterprise '%s'. "
            "Falling back to direct AIC API.", enterprise
        )
        return None
    else:
        log.error("  Failed to create report: %d %s", resp.status_code, resp.text[:200])
        return None


def _wait_for_report(
    client: GitHubClient, enterprise: str, report_id: str
) -> Optional[str]:
    url = f"/enterprises/{enterprise}/settings/billing/usage_reports/{report_id}"
    deadline = time.time() + REPORT_POLL_TIMEOUT

    with tqdm(desc="Waiting for AIC report", unit="s", leave=False) as pbar:
        while time.time() < deadline:
            data = client.get_json(url)
            state = data.get("state", "")
            log.debug("  Report %s state=%s", report_id, state)
            if state == "completed":
                download_url = data.get("download_url") or data.get("url")
                if not download_url:
                    log.error("  AIC report completed but no download_url in response: %s", data)
                    return None
                log.info("  -> AIC report ready (id=%s)", report_id)
                return download_url
            elif state == "failed":
                log.error("  AIC report generation failed: %s", data)
                return None
            else:
                log.debug("  Report state: %s (waiting...)", state or "unknown")
            time.sleep(REPORT_POLL_INTERVAL)
            pbar.update(REPORT_POLL_INTERVAL)

    log.error("  Timed out waiting for AIC report %s after %ds", report_id, REPORT_POLL_TIMEOUT)
    return None


def _parse_csv(raw: bytes) -> dict[str, dict[str, float]]:
    """
    Parse the billing CSV. Expected columns (case-insensitive, partial match):
      date, product, sku, username/login/user, gross_amount/gross_charge,
      net_amount/net_charge, quantity/gross_quantity
    """
    text = raw.decode("utf-8-sig")  # handle BOM if present
    reader = csv.DictReader(io.StringIO(text))

    # Normalize column names
    if reader.fieldnames is None:
        log.warning("AIC report CSV appears empty.")
        return {}

    field_map = _build_field_map(reader.fieldnames)
    log.debug("  CSV columns: %s", reader.fieldnames)
    log.debug("  Field map: %s", field_map)

    usage: dict[str, dict[str, float]] = {}

    for row in reader:
        username = _get(row, field_map, "username", "").strip().lower()
        if not username:
            log.debug("  Skipping CSV row with no username: %s", dict(list(row.items())[:3]))
            continue
        # Only accumulate Copilot-related AIC (ignore Actions, Packages, etc.)
        product = _get(row, field_map, "product", "").lower()
        if product and "copilot" not in product and "ai" not in product:
            log.debug("  Skipping non-Copilot product row: product=%s user=%s", product, username)
            continue

        gross_charge = _float(_get(row, field_map, "gross_amount"))
        net_charge = _float(_get(row, field_map, "net_amount"))
        gross_qty = _float(_get(row, field_map, "quantity"))

        if username not in usage:
            usage[username] = {"gross_charge": 0.0, "net_charge": 0.0, "gross_quantity": 0.0}
        usage[username]["gross_charge"] += gross_charge
        usage[username]["net_charge"] += net_charge
        usage[username]["gross_quantity"] += gross_qty

    return usage


def _build_field_map(fieldnames: list[str]) -> dict[str, str]:
    """Map logical field names to actual CSV column names (case-insensitive fuzzy match)."""
    lower = {f.lower(): f for f in fieldnames}

    def find(*candidates: str) -> str:
        for c in candidates:
            if c in lower:
                return lower[c]
        # Partial match fallback
        for c in candidates:
            for col in lower:
                if c in col:
                    return lower[col]
        return ""

    return {
        "username": find("username", "login", "user", "member"),
        "product": find("product", "sku"),
        "gross_amount": find("gross_amount", "gross_charge", "gross"),
        "net_amount": find("net_amount", "net_charge", "net"),
        "quantity": find("gross_quantity", "quantity", "units"),
    }


def _get(row: dict, field_map: dict, key: str, default: str = "0") -> str:
    col = field_map.get(key, "")
    return row.get(col, default) if col else default


def _float(val: str) -> float:
    try:
        return float(val or 0)
    except (ValueError, TypeError):
        return 0.0


# ---------------------------------------------------------------------------
# Fallback: direct AIC API (per-enterprise aggregate, filtered by user)
# Used when usage reports endpoint is unavailable.
# ---------------------------------------------------------------------------

def fetch_aic_usage_direct(
    client: GitHubClient,
    enterprise: str,
    login: str,
    start_date: date,
    end_date: date,
) -> dict[str, float]:
    """
    Fetch AIC usage for a single user directly via the per-enterprise usage endpoint.
    One API call per user – use sparingly, only as fallback.
    """
    url = f"/enterprises/{enterprise}/settings/billing/ai_credit/usage"
    params: dict[str, Any] = {
        "user": login,
        "year": start_date.year,
        "month": start_date.month,
    }
    if start_date == end_date:
        params["day"] = start_date.day

    try:
        data = client.get_json(url, params=params)
        items = data.get("usageItems", []) if isinstance(data, dict) else []
        gross = sum(_float(str(i.get("grossAmount", 0))) for i in items)
        net = sum(_float(str(i.get("netAmount", 0))) for i in items)
        qty = sum(_float(str(i.get("grossQuantity", 0))) for i in items)
        return {"gross_charge": gross, "net_charge": net, "gross_quantity": qty}
    except Exception as exc:
        log.debug("  Direct AIC fetch for %s failed: %s", login, exc)
        return {"gross_charge": 0.0, "net_charge": 0.0, "gross_quantity": 0.0}


def fetch_aic_budget_per_user(
    client: GitHubClient, enterprise: str, logins: list[str]
) -> dict[str, Optional[float]]:
    """
    Attempt to retrieve per-user AIC budget overrides.
    Returns a dict of login -> budget_usd (None if not set / API unavailable).
    """
    budgets: dict[str, Optional[float]] = {login: None for login in logins}
    url = f"/enterprises/{enterprise}/copilot/billing/budgets"
    try:
        data = client.get_json(url)
        for entry in (data if isinstance(data, list) else data.get("budgets", [])):
            login = (entry.get("login") or entry.get("username") or "").lower()
            amount = entry.get("budget_usd") or entry.get("amount")
            if login and amount is not None:
                budgets[login] = float(amount)
        log.info("  -> Retrieved per-user AIC budgets for %d user(s)", sum(1 for v in budgets.values() if v is not None))
    except Exception as exc:
        log.debug("  Per-user budget endpoint unavailable (%s) – using universal budget from config.", exc)
    return budgets
