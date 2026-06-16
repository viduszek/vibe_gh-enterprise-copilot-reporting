"""Write merged data to CSV or XLSX with configurable headers and column order."""

import csv
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Internal fields that start with _ are excluded from output unless explicitly listed
_PRIVATE_PREFIX = "_"


def write_output(rows: list[dict[str, Any]], filepath: str, fmt: str, config: dict):
    """Write rows to file. fmt is 'csv' or 'xlsx'."""
    output_cfg = config.get("output", {})
    column_order: list[str] = output_cfg.get("column_order", list(rows[0].keys()) if rows else [])
    header_map: dict[str, str] = output_cfg.get("headers", {})

    # Filter to only public columns unless explicitly listed
    columns = [c for c in column_order if not c.startswith(_PRIVATE_PREFIX)]
    display_headers = [header_map.get(c, c) for c in columns]

    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "xlsx":
        _write_xlsx(rows, path, columns, display_headers)
    else:
        _write_csv(rows, path, columns, display_headers)

    log.info("Written %d row(s) to %s (%s)", len(rows), path, fmt.upper())


def _write_csv(
    rows: list[dict], path: Path, columns: list[str], headers: list[str]
):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([_safe(row.get(c)) for c in columns])


def _write_xlsx(
    rows: list[dict], path: Path, columns: list[str], headers: list[str]
):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        log.error("openpyxl is required for XLSX output. Run: pip install openpyxl")
        raise

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Copilot Seats"

    # Header row styling
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(fill_type="solid", fgColor="0D6EFD")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws.row_dimensions[1].height = 30
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align

    # Data rows
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, col in enumerate(columns, start=1):
            ws.cell(row=row_idx, column=col_idx, value=_safe(row.get(col)))

    # Auto-fit column widths (approximate)
    for col_idx, (col, header) in enumerate(zip(columns, headers), start=1):
        max_len = len(str(header))
        for row in rows:
            val = str(_safe(row.get(col)) or "")
            if len(val) > max_len:
                max_len = len(val)
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = min(max_len + 2, 40)

    # Freeze header row
    ws.freeze_panes = "A2"

    wb.save(path)


def _safe(value) -> Any:
    """Convert None to empty string; leave numbers and strings as-is."""
    if value is None:
        return ""
    return value
