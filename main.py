#!/usr/bin/env python3
"""
GitHub Enterprise Copilot Governance Tool
==========================================
Fetches Copilot seat and AI Credit (AIC) usage data for one or more GitHub
Enterprise accounts and exports a flat CSV or XLSX report.

Usage examples:
  python main.py                                 # yesterday's data, default config
  python main.py --enterprise my-ent             # specific enterprise
  python main.py --full_month                    # all days in current month
  python main.py --full_month --month 2025-05    # specific month
  python main.py --calculate                     # estimate API calls only
  python main.py --rate-limit                    # show current rate limit
  python main.py --auth-type github-app          # use GitHub App auth
  python main.py --output xlsx --output-file report.xlsx
  python main.py --no-scim                       # skip email lookup
"""

import argparse
import calendar
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import yaml
from rich.console import Console
from rich.table import Table
from rich import print as rprint

from src.auth import create_auth, AuthError
from src.client import GitHubClient
from src.copilot import fetch_copilot_seats
from src.billing import fetch_aic_usage, fetch_aic_budget_per_user, fetch_aic_usage_direct
from src.scim import fetch_scim_users
from src.processor import process_data
from src.output import write_output

console = Console()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="GitHub Enterprise Copilot Governance Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    p.add_argument(
        "--enterprise", nargs="+", metavar="SLUG",
        help="Enterprise slug(s) to process. Overrides config.yaml enterprises list.",
    )
    p.add_argument(
        "--auth-type", choices=["pat", "github-app"], default=None,
        help="Authentication type (default: from config.yaml).",
    )
    p.add_argument(
        "--date", metavar="YYYY-MM-DD",
        help="Report date. Default: yesterday.",
    )
    p.add_argument(
        "--full_month", action="store_true",
        help="Fetch billing data for the entire month (day-by-day, one report).",
    )
    p.add_argument(
        "--month", metavar="YYYY-MM",
        help="Month to fetch when --full_month is set. Default: current month.",
    )
    p.add_argument(
        "--calculate", action="store_true",
        help="Estimate the number of API calls without making them, then exit.",
    )
    p.add_argument(
        "--rate-limit", action="store_true",
        help="Print current API rate limit status, then exit.",
    )
    p.add_argument(
        "--no-scim", action="store_true",
        help="Skip SCIM email lookup (faster; email column will be empty).",
    )
    p.add_argument(
        "--output", choices=["csv", "xlsx"], default=None,
        help="Output format. Default: from config.yaml (csv).",
    )
    p.add_argument(
        "--output-file", metavar="PATH",
        help="Output file path. Default: copilot_report_<date>.<format>",
    )
    p.add_argument(
        "--config", default="config.yaml", metavar="PATH",
        help="Config file path. Default: config.yaml",
    )
    p.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging.",
    )
    return p


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    cfg_path = Path(path)
    if not cfg_path.exists():
        console.print(f"[red]Config file not found: {path}[/red]")
        console.print("Copy config.yaml.example or create config.yaml – see README.")
        sys.exit(1)
    with open(cfg_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def resolve_enterprises(args: argparse.Namespace, config: dict) -> list[dict]:
    """
    Return a list of enterprise config dicts, each with at least 'slug'.
    Priority: CLI --enterprise flags > config.yaml enterprises list.
    """
    if args.enterprise:
        return [{"slug": s} for s in args.enterprise]

    raw = config.get("enterprises", [])
    if not raw:
        console.print("[red]No enterprises configured.[/red]")
        console.print("Use --enterprise <slug> or add enterprises to config.yaml.")
        sys.exit(1)

    result = []
    for item in raw:
        if isinstance(item, str):
            result.append({"slug": item})
        elif isinstance(item, dict):
            result.append(item)
    return result


def resolve_dates(args: argparse.Namespace, config: dict) -> tuple[date, date]:
    """Return (start_date, end_date) for the reporting window."""
    yesterday = date.today() - timedelta(days=1)
    max_window = int(config.get("aic", {}).get("max_report_window_days", 730))

    if args.full_month:
        if args.month:
            year, month = map(int, args.month.split("-"))
        else:
            year, month = date.today().year, date.today().month
        start = date(year, month, 1)
        days_in_month = calendar.monthrange(year, month)[1]
        end = date(year, month, days_in_month)
        # Cap at yesterday (billing data isn't available for today)
        end = min(end, yesterday)
        # Cap at max window
        earliest = yesterday - timedelta(days=max_window)
        start = max(start, earliest)
        return start, end

    if args.date:
        d = date.fromisoformat(args.date)
        if d > yesterday:
            console.print(f"[yellow]Warning: date {d} is today or in the future. "
                          "Billing data may not be available yet.[/yellow]")
        earliest = yesterday - timedelta(days=max_window)
        if d < earliest:
            console.print(f"[yellow]Warning: date {d} is beyond the {max_window}-day "
                          f"report window. Oldest available: {earliest}.[/yellow]")
        return d, d

    return yesterday, yesterday


def create_client_for_enterprise(
    ent_cfg: dict, args: argparse.Namespace, config: dict
) -> GitHubClient:
    auth_type = ent_cfg.get("auth_type") or args.auth_type or config.get("auth_type", "pat")
    # Per-enterprise config overrides: merge into a copy of global config
    merged = dict(config)
    if "pat" in ent_cfg:
        merged["pat"] = ent_cfg["pat"]
    if "github_app" in ent_cfg:
        merged["github_app"] = ent_cfg["github_app"]
    auth = create_auth(auth_type, merged)
    return GitHubClient(auth, config)


# ---------------------------------------------------------------------------
# Rate limit display
# ---------------------------------------------------------------------------

def print_rate_limit(client: GitHubClient):
    data = client.get_rate_limit()
    resources = data.get("resources", {})

    table = Table(title="GitHub API Rate Limits", show_lines=True)
    table.add_column("Resource", style="cyan")
    table.add_column("Used", justify="right")
    table.add_column("Remaining", justify="right", style="green")
    table.add_column("Limit", justify="right")
    table.add_column("Resets At")

    import time
    for name, info in resources.items():
        reset_str = ""
        if reset_ts := info.get("reset"):
            reset_str = time.strftime("%H:%M:%S UTC", time.gmtime(reset_ts))
        used = info.get("used", info.get("limit", 0) - info.get("remaining", 0))
        table.add_row(
            name,
            str(used),
            str(info.get("remaining", 0)),
            str(info.get("limit", 0)),
            reset_str,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Report name rendering
# ---------------------------------------------------------------------------

def _render_report_name(
    config: dict,
    report_date: date,
    enterprises: list[dict],
    fmt: str,
    is_full_month: bool = False,
) -> str:
    """
    Build the output filename from config.output.report_name_template
    (daily) or config.output.monthly_report_name_template (full-month runs).

    Available placeholders: {date}, {run_date}, {year}, {month}, {day}, {enterprise}.
    """
    output_cfg = config.get("output", {})
    output_dir = output_cfg.get("report_output_dir", "reports")

    if is_full_month:
        template = output_cfg.get(
            "monthly_report_name_template",
            "copilot_monthly_{year}-{month}",
        )
    else:
        template = output_cfg.get("report_name_template", "copilot_report_{date}")

    ent_slug = enterprises[0]["slug"] if len(enterprises) == 1 else "multi"
    name = template.format(
        date=report_date.isoformat(),
        run_date=date.today().isoformat(),
        year=report_date.year,
        month=f"{report_date.month:02d}",
        day=f"{report_date.day:02d}",
        enterprise=ent_slug,
    )
    return f"{output_dir}/{name}.{fmt}"


# ---------------------------------------------------------------------------
# API call estimation
# ---------------------------------------------------------------------------

def print_estimate(enterprises: list[dict], start_date: date, end_date: date, no_scim: bool):
    days = (end_date - start_date).days + 1
    n_ents = len(enterprises)

    calls_per_ent = {
        "Copilot seats (paginated, ~1-5 calls/ent)": "1–5",
        "AIC report create": "1",
        "AIC report poll (avg 3 polls)": "~3",
        "AIC report download": "1",
        "SCIM users (paginated, ~1-3 calls/ent)": "0" if no_scim else "1–3",
        "Per-user AIC budget (if API available)": "1",
    }

    table = Table(title=f"API Call Estimate — {n_ents} enterprise(s), {days} day(s)", show_lines=True)
    table.add_column("Operation", style="cyan")
    table.add_column("Calls/Enterprise")
    table.add_column("Total (est.)")

    total_low, total_high = 0, 0
    for op, count in calls_per_ent.items():
        if "–" in str(count):
            lo, hi = map(int, str(count).split("–"))
        elif "~" in str(count):
            lo = hi = int(str(count).replace("~", ""))
        else:
            lo = hi = int(str(count))
        total_low += lo * n_ents
        total_high += hi * n_ents
        table.add_row(op, str(count), f"{lo * n_ents}–{hi * n_ents}")

    console.print(table)
    rprint(f"\n[bold]Estimated total API calls: {total_low}–{total_high}[/bold]")
    rprint(f"GitHub core rate limit: 5,000 calls/hour")

    if total_high > 4500:
        rprint(f"[yellow]Warning: estimated calls may approach the hourly rate limit.[/yellow]")
    else:
        rprint(f"[green]Well within rate limits.[/green]")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = build_parser()
    args = parser.parse_args()

    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=logging.DEBUG if args.verbose else logging.INFO,
        datefmt="%H:%M:%S",
    )
    # Suppress noisy library loggers unless verbose
    if not args.verbose:
        for name in ("urllib3", "requests", "charset_normalizer"):
            logging.getLogger(name).setLevel(logging.WARNING)

    config = load_config(args.config)
    enterprises = resolve_enterprises(args, config)
    start_date, end_date = resolve_dates(args, config)

    output_fmt = args.output or config.get("output", {}).get("default_format", "csv")
    output_file = args.output_file or _render_report_name(
        config, end_date, enterprises, output_fmt, is_full_month=args.full_month
    )

    # -- Special modes that exit early --
    if args.rate_limit:
        try:
            client = create_client_for_enterprise(enterprises[0], args, config)
            print_rate_limit(client)
        except AuthError as exc:
            console.print(f"[red]Auth error: {exc}[/red]")
            sys.exit(1)
        return

    if args.calculate:
        print_estimate(enterprises, start_date, end_date, args.no_scim)
        return

    # -- Main report run --
    console.rule("[bold blue]GitHub Copilot Governance Report[/bold blue]")
    console.print(f"  Enterprises : {', '.join(e['slug'] for e in enterprises)}")
    console.print(f"  Date range  : {start_date} → {end_date}")
    console.print(f"  Output      : {output_file} ({output_fmt.upper()})")
    console.print(f"  SCIM emails : {'disabled' if args.no_scim else 'enabled'}")
    console.print()

    all_rows = []
    total_api_calls = 0

    for ent_cfg in enterprises:
        slug = ent_cfg["slug"]
        console.rule(f"Enterprise: [cyan]{slug}[/cyan]")

        try:
            client = create_client_for_enterprise(ent_cfg, args, config)
        except AuthError as exc:
            console.print(f"[red]  Auth error for '{slug}': {exc}[/red]")
            console.print("  Skipping this enterprise.")
            continue

        # 1. Copilot seats
        seats = fetch_copilot_seats(client, slug)
        if not seats:
            console.print(f"[yellow]  No Copilot seats found for '{slug}'. Skipping.[/yellow]")
            continue

        logins = [s["login"] for s in seats]

        # 2. AIC usage (billing report or direct fallback)
        aic_usage = fetch_aic_usage(client, slug, start_date, end_date)

        # If usage report endpoint unavailable, fall back to per-user direct API
        if not aic_usage and seats:
            console.print(
                f"  [yellow]Falling back to per-user AIC queries ({len(logins)} calls)...[/yellow]"
            )
            from tqdm import tqdm
            aic_usage = {}
            for login in tqdm(logins, desc="AIC per-user", unit="user"):
                aic_usage[login.lower()] = fetch_aic_usage_direct(
                    client, slug, login, start_date, end_date
                )

        # 3. Per-user AIC budget overrides
        aic_budgets = fetch_aic_budget_per_user(client, slug, [l.lower() for l in logins])

        # 4. SCIM emails
        scim_emails: dict[str, str] = {}
        if not args.no_scim:
            scim_emails = fetch_scim_users(client, slug)

        # 5. Merge and process
        rows = process_data(
            enterprise=slug,
            seats=seats,
            aic_usage=aic_usage,
            scim_emails=scim_emails,
            aic_budgets=aic_budgets,
            config=config,
            report_date=end_date,
        )
        all_rows.extend(rows)
        total_api_calls += client.request_count

        console.print(
            f"  [green]✓[/green] {len(rows)} seat(s) processed. "
            f"API calls used: {client.request_count}"
        )

    console.print()

    if not all_rows:
        console.print("[yellow]No data collected. Report not written.[/yellow]")
        sys.exit(0)

    # 6. Write output
    write_output(all_rows, output_file, output_fmt, config)

    console.rule("[bold green]Done[/bold green]")
    console.print(f"  Rows exported : {len(all_rows)}")
    console.print(f"  Total API calls: {total_api_calls}")
    console.print(f"  Output file   : {output_file}")


if __name__ == "__main__":
    main()
