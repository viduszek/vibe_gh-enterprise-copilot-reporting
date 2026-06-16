"""Merge seat, billing, and SCIM data into flat output rows."""

import logging
from datetime import date, datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

LICENSE_COSTS = {"business": 19.00, "enterprise": 39.00}
DEFAULT_INCLUDED_AIC = {"business": 3000, "enterprise": 7000}


def process_data(
    enterprise: str,
    seats: list[dict],
    aic_usage: dict[str, dict[str, float]],
    scim_emails: dict[str, str],
    aic_budgets: dict[str, Optional[float]],
    config: dict,
    report_date: date,
) -> list[dict[str, Any]]:
    """
    Merge all data sources into a list of flat row dicts.

    Each row corresponds to one Copilot seat holder and contains all
    computed fields ready for CSV/XLSX output.
    """
    aic_cfg = config.get("aic", {})
    credit_value = float(aic_cfg.get("credit_value", 0.01))
    included_map: dict[str, int] = aic_cfg.get("included_credits", DEFAULT_INCLUDED_AIC)
    cost_map: dict[str, float] = aic_cfg.get("license_cost", LICENSE_COSTS)
    universal_budget_usd: Optional[float] = aic_cfg.get("universal_budget_usd")

    today = date.today()
    rows = []

    for seat in seats:
        login = (seat.get("login") or "").lower()
        plan = (seat.get("plan_type") or "unknown").lower()

        created_at = _parse_iso(seat.get("created_at"))
        last_activity_at = _parse_iso(seat.get("last_activity_at"))

        created_days = (today - created_at.date()).days if created_at else None
        last_activity_days = (today - last_activity_at.date()).days if last_activity_at else None

        license_cost = cost_map.get(plan, 0.0)
        included_aic = included_map.get(plan, 0)
        included_usd = included_aic * credit_value

        user_billing = aic_usage.get(login, {})
        gross_charge = user_billing.get("gross_charge", 0.0)
        # API may provide net_charge; if not, calculate from included quota
        raw_net = user_billing.get("net_charge")
        gross_qty = user_billing.get("gross_quantity", 0.0)

        # Determine budget: per-user override > universal > None
        budget_usd = aic_budgets.get(login) if aic_budgets else None
        if budget_usd is None:
            budget_usd = universal_budget_usd

        # Net charge = amount billed above included quota, capped at (budget - included)
        if raw_net and raw_net > 0:
            # Trust API value if available
            net_charge = raw_net
        else:
            net_charge = _calc_net_charge(gross_charge, included_usd, budget_usd)

        rows.append(
            {
                "enterprise": enterprise,
                "username": seat.get("login", ""),
                "email": scim_emails.get(login, ""),
                "license_type": plan.title() if plan != "unknown" else "",
                "license_cost_usd": license_cost,
                "included_aic": included_aic,
                "last_activity_at": _fmt_date(last_activity_at),
                "last_activity_days": last_activity_days,
                "created_at": _fmt_date(created_at),
                "created_days": created_days,
                "aic_budget_usd": budget_usd,
                "aic_gross_charge_usd": round(gross_charge, 6),
                "aic_net_charge_usd": round(net_charge, 6),
                # Internal extras (not in default column_order; add to config if needed)
                "_aic_gross_quantity": round(gross_qty, 2),
                "_plan_type_raw": plan,
                "_report_date": report_date.isoformat(),
            }
        )

    log.info("Processed %d row(s) for enterprise '%s'", len(rows), enterprise)
    return rows


def _calc_net_charge(
    gross_usd: float,
    included_usd: float,
    budget_usd: Optional[float],
) -> float:
    """
    Net charge = amount billed above the included quota, capped at available budget.

    Example: budget=$50, included=$30 → max net = $20.
    If gross=$40 → net = min($40-$30, $50-$30) = min($10, $20) = $10.
    """
    over_included = max(0.0, gross_usd - included_usd)
    if budget_usd is None:
        return over_included
    max_net = max(0.0, budget_usd - included_usd)
    return min(over_included, max_net)


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        # Python 3.11+ handles Z; for 3.9/3.10 replace manually
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _fmt_date(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%d")
