"""
Generate an HTML report from BOM search results (output.json).

Usage:
    python formatter.py                     # reads output.json, writes output.html
    python formatter.py results.json        # reads results.json, writes results.html
    python formatter.py input.json out.html # explicit input & output paths
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from datetime import datetime
from html import escape

from logConfig import configure_logging


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _extract_manufacturer_name(raw: str | dict | None) -> str:
    """Pull a human-readable manufacturer name from the stored value.

    The serialiser sometimes stores the manufacturer as a stringified dict
    like ``"{'id': 13, 'name': 'YAGEO'}"``.
    """
    if raw is None:
        return ""
    if isinstance(raw, dict):
        return raw.get("name", str(raw))
    s = str(raw)
    # Try to parse the stringified dict
    try:
        d = ast.literal_eval(s)
        if isinstance(d, dict):
            return d.get("name", s)
    except (ValueError, SyntaxError):
        pass
    return s


def _extract_mpn_from_url(url: str) -> str:
    """Best-effort extract of the MPN / slug from a DigiKey product URL.

    Example URL:
      https://www.digikey.com/en/products/detail/yageo/CC0402JRNPO8BN150/5883268
    Returns ``CC0402JRNPO8BN150``.
    """
    if not url:
        return ""
    parts = url.rstrip("/").split("/")
    if len(parts) >= 2:
        return parts[-2]  # second-to-last segment is the MPN slug
    return ""


def _fmt_price(price) -> str:
    if price is None:
        return "—"
    try:
        return f"${float(price):,.5g}"
    except (ValueError, TypeError):
        return str(price)


def _fmt_qty(qty) -> str:
    if qty is None:
        return "—"
    try:
        return f"{int(qty):,}"
    except (ValueError, TypeError):
        return str(qty)


# ---------------------------------------------------------------------------
# HTML generation
# ---------------------------------------------------------------------------

_CSS = """\
:root {
    --bg: #0d1117;
    --surface: #161b22;
    --border: #30363d;
    --text: #e6edf3;
    --text-dim: #8b949e;
    --accent: #58a6ff;
    --accent-hover: #79c0ff;
    --green: #3fb950;
    --yellow: #d29922;
    --red: #f85149;
    --row-hover: #1c2128;
}
*, *::before, *::after { box-sizing: border-box; }
html { font-size: 14px; }
body {
    margin: 0; padding: 2rem;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    background: var(--bg); color: var(--text);
    line-height: 1.5;
}
h1 {
    font-size: 1.6rem; font-weight: 600;
    margin: 0 0 .4rem 0;
}
.meta {
    color: var(--text-dim); font-size: .85rem;
    margin-bottom: 1.5rem;
}
.summary-bar {
    display: flex; gap: 1.5rem; flex-wrap: wrap;
    margin-bottom: 1.5rem;
}
.summary-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 8px; padding: .75rem 1.25rem;
    min-width: 140px;
}
.summary-card .label { font-size: .75rem; color: var(--text-dim); text-transform: uppercase; letter-spacing: .05em; }
.summary-card .value { font-size: 1.4rem; font-weight: 600; }

/* ---- Table ---- */
.table-wrap {
    overflow-x: auto; border: 1px solid var(--border);
    border-radius: 8px; background: var(--surface);
}
table {
    width: 100%; border-collapse: collapse;
    white-space: nowrap; font-size: .85rem;
}
thead th {
    position: sticky; top: 0; z-index: 2;
    background: var(--surface); border-bottom: 2px solid var(--border);
    text-align: left; padding: .6rem .75rem;
    color: var(--text-dim); font-weight: 600;
    text-transform: uppercase; font-size: .75rem;
    letter-spacing: .04em;
}
tbody td {
    padding: .55rem .75rem;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
}
tbody tr:hover { background: var(--row-hover); }

a { color: var(--accent); text-decoration: none; }
a:hover { color: var(--accent-hover); text-decoration: underline; }

.tag {
    display: inline-block; font-size: .7rem; font-weight: 600;
    padding: .15em .45em; border-radius: 4px;
    text-transform: uppercase; letter-spacing: .03em;
}
.tag-cap  { background: #1f3a5f; color: #79c0ff; }
.tag-res  { background: #2a1f0d; color: #d29922; }
.tag-ic   { background: #1a2d1a; color: #3fb950; }
.tag-diode{ background: #2d1a2d; color: #bc8cff; }
.tag-fet  { background: #0d2d2d; color: #39d4d4; }
.tag-gen  { background: #272727; color: #8b949e; }

.badge-ok   { color: var(--green); }
.badge-warn { color: var(--yellow); }
.badge-err  { color: var(--red); }
.badge-info { color: var(--accent); }

.products-list { list-style: none; margin: 0; padding: 0; }
.products-list li {
    padding: .3rem 0;
    border-bottom: 1px dashed var(--border);
    white-space: normal;
}
.products-list li:last-child { border-bottom: none; }
.prod-mpn { font-weight: 600; }
.prod-detail { color: var(--text-dim); font-size: .8rem; }
"""

_TYPE_TAG_CLASS = {
    "Capacitor": "tag-cap",
    "Resistor": "tag-res",
    "IC": "tag-ic",
    "Diode": "tag-diode",
    "MOSFET": "tag-fet",
}


def _type_tag(part_type: str) -> str:
    cls = _TYPE_TAG_CLASS.get(part_type, "tag-gen")
    return f'<span class="tag {cls}">{escape(part_type)}</span>'


def _stock_badge(qty) -> str:
    try:
        q = int(qty)
    except (TypeError, ValueError):
        return f'<span class="badge-warn">—</span>'
    if q >= 1000:
        return f'<span class="badge-ok">{q:,}</span>'
    elif q > 0:
        return f'<span class="badge-warn">{q:,}</span>'
    else:
        return f'<span class="badge-err">0</span>'


def _render_products(products: list[dict]) -> str:
    if not products:
        return '<span class="badge-warn">No results</span>'

    items = []
    for p in products:
        url = p.get("product_url", "")
        mpn = p.get("manufacturer_part_number") or _extract_mpn_from_url(url)
        mfr = _extract_manufacturer_name(p.get("manufacturer"))
        price = _fmt_price(p.get("unit_price"))
        stock = p.get("quantity_available")
        desc = p.get("description", "")
        tol = p.get("tolerance", "")
        tol_mismatch = bool(p.get("tolerance_mismatch"))
        tol_unknown = bool(p.get("tolerance_unknown"))

        link = f'<a href="{escape(url)}" target="_blank">{escape(mpn)}</a>' if url else escape(mpn)

        detail_parts = []
        if mfr:
            detail_parts.append(escape(mfr))
        detail_parts.append(price)
        detail_parts.append(f"Stock: {_stock_badge(stock)}")
        if tol:
            tol_text = escape(str(tol))
            if tol_mismatch:
                detail_parts.append(f'<span class="badge-err">Tolerance: {tol_text} (mismatch)</span>')
            elif tol_unknown:
                detail_parts.append(f'<span class="badge-warn">Tolerance: {tol_text} (unverified)</span>')
            else:
                detail_parts.append(f'<span class="badge-ok">Tolerance: {tol_text}</span>')
        elif tol_unknown:
            detail_parts.append('<span class="badge-warn">Tolerance: unknown</span>')
        if desc:
            detail_parts.append(escape(desc))

        detail = " · ".join(detail_parts)
        items.append(
            f'<li><span class="prod-mpn">{link}</span>'
            f'<br><span class="prod-detail">{detail}</span></li>'
        )

    return f'<ul class="products-list">{"".join(items)}</ul>'


def generate_html(results: list[dict]) -> str:
    """Build a complete HTML document from the list of result dicts."""

    # Summaries
    total_entries = len(results)
    matched = sum(1 for r in results if r.get("matched_product_count", 0) > 0)
    unmatched = total_entries - matched
    errors = sum(1 for r in results if r.get("error"))

    total_bom_qty = sum(r.get("quantity", 0) for r in results)
    unique_types = sorted({r.get("part_type", "?") for r in results})

    rows: list[str] = []
    for r in results:
        ref = escape(r.get("references", ""))
        qty = r.get("quantity", "")
        val = escape(r.get("value", ""))
        pkg = escape(r.get("package", "") or "—")
        pt = r.get("part_type", "")
        voltage = r.get("voltage", "")
        voltage_disp = f'{escape(str(voltage))}V' if voltage else "—"
        power = r.get("required_power_rating", 0)
        power_disp = f'{power:g}W' if power else "—"
        required_tol = r.get("required_tolerance_percent")
        tol_mismatch_count = int(r.get("tolerance_mismatch_count", 0) or 0)
        tol_unknown_count = int(r.get("tolerance_unknown_count", 0) or 0)
        tol_required_disp = f"≤ {required_tol:g}%" if required_tol is not None else "—"

        if required_tol is None:
            tol_status = '<span class="badge-info">No tolerance in BOM</span>'
        elif tol_mismatch_count > 0:
            tol_status = f'<span class="badge-err">{tol_mismatch_count} mismatch</span>'
        elif tol_unknown_count > 0:
            tol_status = f'<span class="badge-warn">{tol_unknown_count} unverified</span>'
        else:
            tol_status = '<span class="badge-ok">OK</span>'

        kw = escape(r.get("search_keywords", ""))
        products_html = _render_products(r.get("matched_products", []))
        n_match = r.get("matched_product_count", 0)
        n_total = r.get("matched_product_count_total", n_match)
        error = r.get("error", "")

        status = ""
        if error:
            status = f'<span class="badge-err" title="{escape(error)}">ERROR</span>'
        elif n_match > 0:
            if n_total != n_match:
                status = f'<span class="badge-ok">{n_match}/{n_total} shown</span>'
            else:
                status = f'<span class="badge-ok">{n_match} found</span>'
        else:
            status = '<span class="badge-warn">0 found</span>'

        rows.append(f"""<tr>
<td>{ref}</td>
<td>{qty}</td>
<td>{_type_tag(pt)}</td>
<td>{val}</td>
<td>{pkg}</td>
<td>{voltage_disp}</td>
<td>{power_disp}</td>
<td>{tol_required_disp}</td>
<td>{tol_status}</td>
<td>{status}</td>
<td>{products_html}</td>
</tr>""")

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BOM Order Report</title>
<style>
{_CSS}
</style>
</head>
<body>

<h1>BOM Order Report</h1>
<p class="meta">Generated {timestamp} &middot; Types: {", ".join(unique_types)}</p>

<div class="summary-bar">
  <div class="summary-card">
    <div class="label">BOM Lines</div>
    <div class="value">{total_entries}</div>
  </div>
  <div class="summary-card">
    <div class="label">Total Parts</div>
    <div class="value">{total_bom_qty}</div>
  </div>
  <div class="summary-card">
    <div class="label badge-ok">Matched</div>
    <div class="value">{matched}</div>
  </div>
  <div class="summary-card">
    <div class="label badge-warn">Unmatched</div>
    <div class="value">{unmatched}</div>
  </div>
  <div class="summary-card">
    <div class="label badge-err">Errors</div>
    <div class="value">{errors}</div>
  </div>
</div>

<div class="table-wrap">
<table>
<thead>
<tr>
  <th>Reference</th>
  <th>Qty</th>
  <th>Type</th>
  <th>Value</th>
  <th>Package</th>
  <th>Voltage</th>
  <th>Power</th>
    <th>Req Tol</th>
    <th>Tolerance Check</th>
  <th>Status</th>
  <th>DigiKey Results</th>
</tr>
</thead>
<tbody>
{"".join(rows)}
</tbody>
</table>
</div>

</body>
</html>"""

    return html


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    configure_logging()
    input_path = sys.argv[1] if len(sys.argv) > 1 else "output.json"
    if len(sys.argv) > 2:
        output_path = sys.argv[2]
    else:
        output_path = os.path.splitext(input_path)[0] + ".html"

    with open(input_path, "r", encoding="utf-8") as f:
        results = json.load(f)

    html = generate_html(results)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"Wrote {output_path} ({len(results)} entries)")


if __name__ == "__main__":
    main()
