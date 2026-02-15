"""
Convert BOM Orderer JSON output into an Excel spreadsheet.

Usage:
    python json_to_excel.py
    python json_to_excel.py output.json
    python json_to_excel.py output.json bom_report.xlsx
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

try:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Font
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "Missing dependency 'openpyxl'. Install with: pip install openpyxl"
    ) from exc


DEFAULT_INPUT = "output.json"
DEFAULT_OUTPUT = "output.xlsx"


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _tolerance_status(part: dict[str, Any], first_candidate: dict[str, Any] | None) -> str:
    required_tol = part.get("required_tolerance_percent")
    if required_tol is None:
        return "N/A"

    if not first_candidate:
        return "NO MATCH"

    if first_candidate.get("tolerance_mismatch"):
        return "FAIL"
    if first_candidate.get("tolerance_unknown"):
        return "UNKNOWN"
    return "PASS"


def _first_candidate(part: dict[str, Any]) -> dict[str, Any] | None:
    products = part.get("matched_products") or []
    if not products:
        return None
    return products[0]


def build_rows(parts: list[dict[str, Any]]) -> list[list[Any]]:
    rows: list[list[Any]] = []

    for part in parts:
        first = _first_candidate(part)

        first_price = _as_float(first.get("unit_price")) if first else None
        quantity = part.get("quantity", 0) or 0
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            quantity = 0

        line_total = first_price * quantity if first_price is not None else None
        total_found = part.get("matched_product_count_total", part.get("matched_product_count", 0))

        rows.append(
            [
                part.get("references", ""),
                quantity,
                part.get("part_type", ""),
                part.get("value", ""),
                part.get("footprint", ""),
                part.get("package", ""),
                part.get("voltage", ""),
                part.get("required_power_rating", None),
                part.get("required_tolerance_percent", None),
                _tolerance_status(part, first),
                bool(part.get("error")),
                total_found,
                first.get("manufacturer_part_number", "") if first else "",
                first.get("manufacturer", "") if first else "",
                first_price,
                first.get("product_url", "") if first else "",
                line_total,
            ]
        )

    return rows


def write_excel(parts: list[dict[str, Any]], output_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    if ws is None:
        raise RuntimeError("Failed to create worksheet")
    ws.title = "BOM Summary"

    headers = [
        "References",
        "Quantity",
        "Part Type",
        "Value",
        "Footprint",
        "Package",
        "Voltage",
        "Required Power (W)",
        "Required Tolerance (%)",
        "Tolerance Match Status",
        "Has Error",
        "Candidates Found",
        "First Candidate MPN",
        "First Candidate Manufacturer",
        "First Candidate Unit Price",
        "First Candidate Link",
        "Line Total Per Unit",
    ]

    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    rows = build_rows(parts)
    for row in rows:
        ws.append(row)

    if rows:
        start_row = 2
        end_row = len(rows) + 1
        total_row = end_row + 2

        ws[f"A{total_row}"] = "TOTAL COST PER UNIT"
        ws[f"A{total_row}"].font = Font(bold=True)
        ws[f"Q{total_row}"] = f"=SUM(Q{start_row}:Q{end_row})"
        ws[f"Q{total_row}"].font = Font(bold=True)

    # Basic numeric formatting
    for row_idx in range(2, ws.max_row + 1):
        ws[f"O{row_idx}"].number_format = "$#,##0.00000"
        ws[f"Q{row_idx}"].number_format = "$#,##0.00000"

    # Simple auto width for readability
    for col_idx, col in enumerate(ws.columns, start=1):
        max_len = 0
        col_letter = get_column_letter(col_idx)
        for cell in col:
            value = "" if cell.value is None else str(cell.value)
            if len(value) > max_len:
                max_len = len(value)
        ws.column_dimensions[col_letter].width = min(max_len + 2, 80)

    wb.save(output_path)


def main() -> None:
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(DEFAULT_INPUT)
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(DEFAULT_OUTPUT)

    if not in_path.exists():
        raise SystemExit(f"Input JSON not found: {in_path}")

    with in_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise SystemExit("Expected top-level JSON array of BOM lines")

    write_excel(data, out_path)
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
