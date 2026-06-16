# GitHub Enterprise Copilot Governance Tool

Fetch Copilot seat data and AI Credit (AIC) usage for one or more GitHub Enterprise accounts and export a flat CSV or XLSX report — with a single daily GitHub Actions run.

---

## What it reports

| Column | Source | Notes |
|--------|--------|-------|
| Enterprise | config | Slug of the GitHub Enterprise account |
| GitHub Username | Copilot Seats API | |
| Email Address | SCIM API | EMU only; requires classic PAT with `scim:enterprise` scope |
| License Type | Copilot Seats API | Business / Enterprise |
| License Cost (USD/mo) | config | $19 Business · $39 Enterprise |
| Included AIC | config | 3,000 Business · 7,000 Enterprise |
| Last Activity Date | Copilot Seats API | |
| Last Activity (days ago) | computed | Days since last Copilot use |
| Seat Created Date | Copilot Seats API | |
| Seat Age (days) | computed | Days since seat was assigned |
| AIC Budget (USD) | Budget API / config | Per-user override; falls back to universal budget |
| AIC Gross Charge (USD) | Billing report CSV | Total AIC consumed in the reporting period |
| AIC Net Charge (USD) | computed / Billing API | Amount billed above the included quota (capped at budget) |

Column names and order are fully configurable in `config.yaml`.

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure

Copy `config.yaml` and fill in your enterprise slug(s). See the inline comments in that file for all options, including multi-enterprise and mixed-auth setups.

### 3. Provide credentials

**Option A — Personal Access Token (recommended; required for SCIM email lookup)**

```bash
export GH_ENTERPRISE_PAT=ghp_...
```

Required classic PAT scopes:
- `manage_billing:copilot` — read Copilot seats and billing
- `read:enterprise` — read enterprise metadata
- `scim:enterprise` — SCIM user email lookup (EMU only; classic PAT only)

**Option B — GitHub App**

```bash
export GH_APP_ID=123456
export GH_APP_INSTALLATION_ID=78901234
export GH_APP_PRIVATE_KEY="$(cat my-app.private-key.pem)"
```

Required App permissions: *Copilot Business management (Read)*, *Billing (Read)*.  
Note: GitHub Apps cannot call the SCIM API — use `--no-scim` or switch to a PAT.

---

## Usage

### Quick start

```bash
# Yesterday's data, default config
python main.py

# Specific date
python main.py --date 2025-06-01

# Full current month (one billing report, all days)
python main.py --full_month

# Full specific month
python main.py --full_month --month 2025-05

# XLSX output with a custom filename
python main.py --output xlsx --output-file reports/june-2025.xlsx
```

### Authentication options

```bash
# GitHub App instead of PAT
python main.py --auth-type github-app

# GitHub App, skip SCIM (App cannot call SCIM API)
python main.py --auth-type github-app --no-scim
```

### Multiple enterprises

Defined in `config.yaml` (see the inline examples there) — no CLI flag needed:

```bash
python main.py
```

Or pass slugs directly on the CLI (uses the global auth from config):

```bash
python main.py --enterprise acme-corp subsidiary-inc
```

### Planning and diagnostics

```bash
# Estimate API calls for a run before executing it
python main.py --calculate

# Estimate for a full-month run across two enterprises
python main.py --calculate --full_month --enterprise acme-corp subsidiary-inc

# Show current API rate limit status (does not count against the limit)
python main.py --rate-limit

# Show current rate limit for a specific enterprise's credentials
python main.py --rate-limit --enterprise acme-corp --auth-type github-app
```

### Verbose output

```bash
# Debug logging — shows every API call number, URL, and response code
python main.py --verbose
```

### Combining options

```bash
# Full month, XLSX, GitHub App auth, skip SCIM, verbose
python main.py \
  --full_month --month 2025-05 \
  --auth-type github-app --no-scim \
  --output xlsx --output-file reports/may-2025.xlsx \
  --verbose

# Two enterprises, yesterday, CSV, custom config file
python main.py \
  --enterprise acme-corp subsidiary-inc \
  --config configs/acme.yaml \
  --output-file reports/daily-$(date +%F).csv

# First run: missing a few days of data — fetch last 7 days manually
for d in $(seq 6 -1 0); do
  python main.py --date $(date -v -${d}d +%Y-%m-%d) --output-file "reports/day-$d.csv"
done
```

---

## Output fields explained

### AIC Net Charge formula

```
included_usd  = included_aic × $0.01
over_included = max(0, gross_charge - included_usd)
max_net       = max(0, budget_usd - included_usd)   # 0 if no budget set → uncapped
net_charge    = min(over_included, max_net)
```

**Example:** Business plan, `universal_budget_usd = 50`, gross = $45  
→ `included = $30`, `over = $15`, `max_net = $20`, **net = $15**

**Example:** Business plan, `universal_budget_usd = 50`, gross = $60  
→ `included = $30`, `over = $30`, `max_net = $20`, **net = $20** (capped at budget headroom)

### AIC Budget

Priority order:
1. Per-user budget from GitHub's Budget API (if the endpoint is available)
2. `universal_budget_usd` from `config.yaml`
3. `null` — no cap, net charge = gross above included quota

---

## How daily data works

Understanding the data pipeline is important before running this in production.

### The billing propagation delay

GitHub does not expose billing data in real time. Usage from calendar day **D** becomes available approximately **6–12 hours after midnight UTC** on day **D+1**. The workflow fires at **10:00 UTC**, which means it always targets *yesterday* and has a comfortable margin over the worst-case propagation delay.

```
User uses Copilot on June 16 (any time)
  → GitHub ingests usage into billing pipeline
  → Data available by ~08:00 UTC on June 17
  → Workflow fires at 10:00 UTC on June 17
  → Report covers June 16
```

### What is a "daily" snapshot vs. cumulative?

The two main data sources behave differently:

| Data | Type | What it shows |
|------|------|---------------|
| Copilot seats | **Live snapshot** | Current seat assignments — who has a seat *right now* |
| AIC usage (billing report) | **Period total** | Sum of AI credits consumed within the requested date range |

This matters in edge cases:
- A user who had a seat on June 16 but was de-provisioned on June 17 will appear in the billing report for June 16 but **not** in the seats snapshot. Their username may still appear in the output (matched from the billing CSV), but the seat fields (license type, last activity) will be missing.
- A user assigned a seat today with zero usage will appear in the seats snapshot with `aic_gross_charge = 0`.

### Billing report lifecycle (per run)

Each run calls three API endpoints in sequence for AIC data:

```
1. POST /enterprises/{slug}/settings/billing/usage_reports
   → 202 Accepted, report_id = 42

2. GET  /enterprises/{slug}/settings/billing/usage_reports/42
   → poll every 10s until state = "completed" (typically 30–120s)
   → response includes download_url

3. GET  <download_url>
   → download CSV, parse per-user totals
```

This is **1 report per enterprise per run**, regardless of how many users the enterprise has — much cheaper than one API call per user.

### Monthly cumulative reports

On the **1st of each month**, the scheduled run automatically generates a second report covering the entire previous month, in addition to the regular daily report for yesterday (= the last day of the previous month).

```
Scheduled run on 2025-07-01 10:00 UTC:
  → Daily report    for 2025-06-30   (copilot_report_2025-06-30.csv)
  → Monthly report  for June 2025    (copilot_monthly_2025-06.csv)
```

The monthly report uses `output.monthly_report_name_template` from `config.yaml` (default: `copilot_monthly_{year}-{month}`). Both files are uploaded as a single workflow artifact and passed through all enabled delivery options (git archive, SharePoint). If SharePoint delivery is enabled, the monthly report is routed to `delivery.sharepoint.monthly_folder_path` rather than the daily folder.

To trigger a monthly report manually without waiting for the 1st, use the `force_monthly` workflow input. Pair it with the `month` input to target a specific month.

### Handling a missed run

If the workflow did not run on a given day (outage, misconfiguration, etc.), use the manual trigger to backfill:

| Scenario | What to do |
|----------|-----------|
| 1 missed day | Set `date` input to the missed date (e.g. `2025-06-14`) |
| 2–30 missed days | Set `backfill_days` to the number of days (e.g. `5`) |
| Entire missed month | Enable `full_month`, set `month` to `2025-05` |
| First run ever | Run `--full_month` for the current month, then let daily runs take over |

Backfill creates one report file per day so individual days can be re-run without overwriting others.

### Month boundaries

On the 1st of a new month, yesterday is the last day of the previous month. The workflow handles this correctly: it simply requests that date from the billing API. No special handling is needed.

For a complete monthly summary report (e.g. to send to finance), trigger `full_month` on the 1st or 2nd of the following month — by then all days are settled.

### Rate limits in practice

A typical daily run against one enterprise uses:

| Operation | API calls |
|-----------|-----------|
| Copilot seats (100 users, page size 100) | 1–2 |
| AIC report create | 1 |
| AIC report poll (avg 5 polls × 10s) | ~5 |
| AIC report download | 1 |
| SCIM users (100 users, page size 100) | 1–2 |
| Per-user budget check | 1 |
| Rate limit preflight | 1 |
| **Total** | **~12–13** |

GitHub's core REST limit is 5,000 calls/hour. Even a backfill of 30 days across 3 enterprises stays well under 2,000 calls. Use `--calculate` (or the `dry_run` workflow input) to get an exact estimate before a large run.

---

## GitHub Actions

The workflow at `.github/workflows/copilot-report.yml` runs daily at **10:00 UTC**.

### Secrets to configure in your repository

| Secret | Required for | Value |
|--------|-------------|-------|
| `GH_ENTERPRISE_PAT` | PAT auth | Classic PAT (see scopes above) |
| `GH_APP_ID` | GitHub App auth | App ID integer |
| `GH_APP_PRIVATE_KEY` | GitHub App auth | Full PEM private key |
| `GH_APP_INSTALLATION_ID` | GitHub App auth | Installation ID integer |

For multiple enterprises with separate tokens, add each token as a distinct secret and reference the correct `env_var` name in `config.yaml`.

### Manual trigger inputs

| Input | Default | Description |
|-------|---------|-------------|
| `date` | yesterday | Specific date (YYYY-MM-DD) |
| `full_month` | false | Single report covering the whole month |
| `month` | — | Month for `full_month` / `force_monthly` (YYYY-MM) |
| `backfill_days` | — | Fetch last N days, one file per day (max 30) |
| `force_monthly` | false | Generate a monthly cumulative report regardless of calendar day |
| `enterprise` | from config | Space-separated slugs to override config |
| `output_format` | csv | `csv` or `xlsx` |
| `auth_type` | pat | `pat` or `github-app` |
| `no_scim` | false | Skip SCIM email lookup |
| `dry_run` | false | Print rate limit + call estimate, then exit |
| `verbose` | false | Show every API call in the log |

Reports are uploaded as workflow artifacts (retained 90 days).

### Report delivery options

Delivery is configured in `config.yaml` under the `delivery:` key. Both options are disabled by default. Enable either or both by setting `enabled: true` — no changes to the workflow file required.

#### Option A — Commit reports to this repository

```yaml
# config.yaml
delivery:
  git_archive:
    enabled: true
    branch: reports-archive
    folder_path: ""                 # optional — see below
    commit_message_template: "chore: Copilot report {date} [{mode}]"
```

Commits every generated report to a dedicated orphan branch, keeping the main branch clean. The commit message template supports `{date}`, `{run_date}`, and `{mode}` placeholders.

**`folder_path`** controls where within the branch the files are placed:

| `folder_path` | Result on the branch |
|---------------|---------------------|
| `""` (blank) | `reports/copilot_report_2025-06-16.csv` (the `reports/` dir is committed as-is) |
| `"data"` | `data/copilot_report_2025-06-16.csv` |
| `"finance/copilot/daily"` | `finance/copilot/daily/copilot_report_2025-06-16.csv` |

When `folder_path` is set, the `reports/` wrapper is stripped — files land directly inside `folder_path`. Subdirectories are created automatically.

**One-time branch setup:**
```bash
git checkout --orphan reports-archive
git rm -rf . && git commit --allow-empty -m "chore: init reports archive"
git push origin reports-archive && git checkout main
```

**Permissions — choose one:**

| Option | How |
|--------|-----|
| `GITHUB_TOKEN` (simplest) | Change `permissions: contents: read` → `contents: write` at the top of the workflow file |
| PAT secret | Add `REPO_WRITE_PAT` (classic PAT with `repo` scope) and uncomment the `git remote set-url` line in the workflow step |

#### Option B — Upload reports to SharePoint

```yaml
# config.yaml
delivery:
  sharepoint:
    enabled: true
    site_id: "contoso.sharepoint.com,abc123...,def456..."
    drive_id: "b!abc123..."
    folder_path: "Copilot Reports/Daily"
    monthly_folder_path: "Copilot Reports/Monthly"
```

Uploads every file in `reports/` to a SharePoint document library via the Microsoft Graph API. Daily reports go to `folder_path`; monthly cumulative reports are routed to `monthly_folder_path`. No third-party GitHub Actions required — just `curl`.

`site_id` and `drive_id` are identifiers, not credentials — safe to commit in `config.yaml`.

**Azure App Registration (one-time):**
1. Azure Portal → Azure AD → App registrations → New registration
2. API permissions → Microsoft Graph → Application → `Files.ReadWrite.All` → Grant admin consent
3. Certificates & secrets → New client secret (copy the value)
4. Note the **Application (client) ID** and **Directory (tenant) ID**

**Finding your SharePoint IDs:**
```
# Site ID
GET https://graph.microsoft.com/v1.0/sites/contoso.sharepoint.com:/sites/YourSiteName

# Drive ID (document library list)
GET https://graph.microsoft.com/v1.0/sites/{site-id}/drives
```

**Secrets to add to the repository** (credentials only):

| Secret | What it holds |
|--------|--------------|
| `AZURE_TENANT_ID` | Directory (tenant) ID |
| `AZURE_CLIENT_ID` | Application (client) ID |
| `AZURE_CLIENT_SECRET` | Client secret value |

The workflow gets a short-lived OAuth token on each run (client credentials flow) and does one `PUT` per file. Files are created on first upload and overwritten on subsequent runs with the same name.

---

## Configuration reference

See `config.yaml` — every option is documented inline. Key things you can change without touching any code:

- **Column names** — edit the `output.headers` map
- **Column order / visibility** — reorder or remove entries from `output.column_order`
- **Date format** — change `output.date_format` (strftime string)
- **AIC included quota** — edit `aic.included_credits.business` / `enterprise`
- **License costs** — edit `aic.license_cost`
- **Universal budget** — edit `aic.universal_budget_usd`
- **Output format default** — change `output.default_format` to `xlsx`
- **Report filename (daily)** — `output.report_name_template` (see below)
- **Report filename (monthly)** — `output.monthly_report_name_template`
- **Output directory** — `output.report_output_dir`
- **Delivery destinations** — `delivery.git_archive` / `delivery.sharepoint` (see below)

### Report name customisation

The filename of every generated report is controlled by `output.report_name_template` in `config.yaml`. The extension (`.csv` / `.xlsx`) is appended automatically.

**Available placeholders:**

| Placeholder | Example | Description |
|-------------|---------|-------------|
| `{date}` | `2025-06-16` | End date of the reporting period |
| `{run_date}` | `2025-06-17` | Date `main.py` was executed (today) |
| `{year}` | `2025` | 4-digit year of the report date |
| `{month}` | `06` | 2-digit month of the report date |
| `{day}` | `16` | 2-digit day of the report date |
| `{enterprise}` | `acme-corp` | Enterprise slug (or `multi` when multiple enterprises are combined into one run) |

**Examples:**

```yaml
# Default — simple date suffix
report_name_template: "copilot_report_{date}"
# → reports/copilot_report_2025-06-16.csv

# Per-enterprise, year/month subfolder (creates the subfolder automatically)
report_name_template: "{enterprise}/{year}-{month}/copilot_{day}"
# → reports/acme-corp/2025-06/copilot_16.csv

# Run-date in name (useful to distinguish a backfill from the original run)
report_name_template: "copilot_{date}_generated{run_date}"
# → reports/copilot_2025-06-14_generated2025-06-17.csv

# Compact numeric format
report_name_template: "copilot_{year}{month}{day}"
# → reports/copilot_20250616.csv
```

The `--output-file` CLI flag always overrides the template. The backfill mode sets `--output-file` explicitly for each day (so each day gets a distinct name regardless of the template).

The output directory (`output.report_output_dir`) is prepended to the template result. If the template itself contains `/` separators, subdirectories are created automatically.

### Delivery configuration reference

The `delivery:` section in `config.yaml` controls where reports are sent after generation. All delivery runs after the artifact upload and applies to every file under `reports/` (including the monthly report when it is generated).

```yaml
delivery:

  git_archive:
    enabled: false                          # true = commit to the archive branch
    branch: reports-archive                 # target branch (must exist, see setup above)
    folder_path: ""                         # subfolder within the branch ("" = reports/ at root)
    commit_message_template: "chore: Copilot report {date} [{mode}]"
    # Placeholders: {date}, {run_date}, {mode}

  sharepoint:
    enabled: false                          # true = upload via Microsoft Graph API
    site_id: ""                             # from: GET /sites/<hostname>:/sites/<name>
    drive_id: ""                            # from: GET /sites/{site-id}/drives
    folder_path: "Copilot Reports"          # daily reports target folder
    monthly_folder_path: "Copilot Reports/Monthly"  # monthly report target folder
```

The workflow reads this section at runtime using Python. Changing `enabled` in `config.yaml` and pushing to the default branch is all that is needed to toggle a delivery method on or off.

---

## Changelog

### v1.0.0 — 2026-06-16

- Initial release
- Copilot seats API: username, license type, created date, last activity
- AIC billing via async usage report (POST → poll → download CSV)
- Per-user AIC direct API fallback when report endpoint is unavailable
- SCIM email lookup for EMU enterprises
- Per-user AIC budget API with `universal_budget_usd` fallback
- Net charge computation (gross − included quota, capped at budget headroom)
- PAT and GitHub App authentication (auto-refreshing installation tokens)
- CSV and XLSX output with configurable headers and column order
- `--calculate` flag for API call estimation before running
- `--rate-limit` flag for live rate limit status
- `--full_month` flag with automatic date range and max-window capping
- Multi-enterprise support (separate auth per enterprise)
- GitHub Actions workflow with daily schedule and manual dispatch
- Workflow inputs: date, full_month, backfill_days, enterprise override, dry_run, verbose
- Backfill mode: one report file per day, oldest-first, max 30 days
- Job summary written to Actions UI after every run
- Shell injection protection in workflow inputs
- `config.yaml`: `output.report_name_template` with `{date}`, `{run_date}`, `{year}`, `{month}`, `{day}`, `{enterprise}` placeholders
- `config.yaml`: `output.monthly_report_name_template` for monthly cumulative reports
- `config.yaml`: `output.report_output_dir` to configure the reports directory
- `config.yaml`: `delivery.git_archive` — enable/configure committing reports to a branch in this repo
- `config.yaml`: `delivery.sharepoint` — enable/configure upload to SharePoint via Microsoft Graph API
- Workflow: delivery steps are now config-driven (enabled via `config.yaml`, not by uncommenting workflow YAML)
- Workflow: monthly cumulative report auto-generated on the 1st of each month (scheduled) or via `force_monthly` input
- Workflow: monthly reports routed to `delivery.sharepoint.monthly_folder_path` when SharePoint delivery is enabled
- Workflow: `force_monthly` input to manually trigger monthly report generation on any day
- Workflow: job summary now shows monthly report status and delivery method states
# vibe_gh-enterprise-copilot-reporting
# vibe_gh-enterprise-copilot-reporting
