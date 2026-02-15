"""
BOM Orderer — load a KiCad BOM CSV, search DigiKey for matching parts,
and write the results to a JSON report.
"""

from __future__ import annotations

import json
import re
import sys

import toml
from loguru import logger

from logConfig import configure_logging
from parsing import parseData
from dkinterface import initializeEnvironment, setDigikeyLogging
from part_handlers import get_handler, get_ref_prefix, PartSearchResult, configure_handler_settings
import subprocess


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BOM_FILE = "BOM.csv"
OUTPUT_FILE = "output.json"
CONFIG_FILE = "digikey-data.toml"
CACHE_DIR = "digikey-cache"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_bom(path: str) -> list[dict]:
    """Read the BOM CSV and return a list of component dicts."""
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    if len(lines) < 2:
        logger.error("BOM file is empty or has no data rows")
        return []

    header = lines[0]
    data_lines = lines[1:]
    return parseData(header, data_lines)


def should_skip(entry: dict) -> bool:
    """Return True for entries that should not be ordered."""
    if entry.get("Exclude from BOM", "").strip():
        return True
    if entry.get("DNP", "").strip():
        return True
    # Skip test points and mounting holes
    prefix = get_ref_prefix(entry.get("Reference", ""))
    if prefix in {"TP", "H"}:
        return True
    return False


def _extract_tolerance_percent(raw: str) -> float | None:
    if not raw:
        return None

    match = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", str(raw).replace("±", ""))
    if not match:
        return None

    try:
        return abs(float(match.group(1)))
    except (ValueError, TypeError):
        return None


def _required_tolerance_percent(result: PartSearchResult) -> float | None:
    for source in [result.value, result.description]:
        tol = _extract_tolerance_percent(source)
        if tol is not None:
            return tol
    return None


def result_to_dict(result: PartSearchResult, report_product_limit: int) -> dict:
    """Serialise a PartSearchResult into a JSON-safe dict."""
    required_tolerance = _required_tolerance_percent(result)

    products = []
    total_match_count = len(result.matched_products)
    tolerance_mismatch_count = 0
    tolerance_unknown_count = 0

    for p in result.matched_products:
        params = {param.parameter_text: param.value_text for param in (getattr(p, "parameters", None) or [])}
        product_tolerance_raw = params.get("Tolerance", "")
        product_tolerance = _extract_tolerance_percent(product_tolerance_raw)

        tolerance_mismatch = False
        tolerance_unknown = False
        if required_tolerance is not None:
            if product_tolerance is None:
                tolerance_unknown = True
            elif product_tolerance > required_tolerance:
                tolerance_mismatch = True

        if tolerance_mismatch:
            tolerance_mismatch_count += 1
        if tolerance_unknown:
            tolerance_unknown_count += 1

        prod = {
            "digikey_part_number": getattr(p, "digi_key_part_number", None),
            "manufacturer_part_number": getattr(p, "manufacturer_part_number", None),
            "manufacturer": getattr(p, "manufacturer", {}).get("name", "") if isinstance(getattr(p, "manufacturer", None), dict) else str(getattr(p, "manufacturer", "")),
            "description": getattr(p, "product_description", ""),
            "unit_price": getattr(p, "unit_price", None),
            "quantity_available": getattr(p, "quantity_available", None),
            "product_url": getattr(p, "product_url", ""),
            "tolerance": product_tolerance_raw,
            "tolerance_percent": product_tolerance,
            "tolerance_mismatch": tolerance_mismatch,
            "tolerance_unknown": tolerance_unknown,
        }
        products.append(prod)

    products = products[:report_product_limit]
    has_tolerance_mismatch = tolerance_mismatch_count > 0 or tolerance_unknown_count > 0

    return {
        "references": result.references,
        "quantity": result.quantity,
        "value": result.value,
        "description": result.description,
        "footprint": result.footprint,
        "voltage": result.voltage,
        "part_type": result.part_type,
        "search_keywords": result.search_keywords,
        "numeric_value": result.numeric_value,
        "unit": result.unit,
        "package": result.package,
        "required_voltage_rating": result.required_voltage_rating,
        "required_power_rating": result.required_power_rating,
        "required_tolerance_percent": required_tolerance,
        "has_tolerance_mismatch": has_tolerance_mismatch,
        "tolerance_mismatch_count": tolerance_mismatch_count,
        "tolerance_unknown_count": tolerance_unknown_count,
        "matched_product_count_total": total_match_count,
        "matched_product_count": len(products),
        "report_product_limit": report_product_limit,
        "matched_products": products,
        "error": result.error,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    configure_logging()
    # Load configuration
    toml_data = toml.load(CONFIG_FILE)
    client_id = toml_data.get("client_id", "")
    client_secret = toml_data.get("client_secret", "")
    report_product_limit = max(1, int(toml_data.get("report_product_limit", 10)))
    query_product_limit = max(1, int(toml_data.get("query_product_limit", max(10, report_product_limit * 2))))
    specific_query_limit = max(1, int(toml_data.get("specific_query_limit", max(5, report_product_limit))))

    if not client_id or not client_secret:
        logger.error("client_id / client_secret missing in config")
        sys.exit(1)

    # Initialise DigiKey API
    initializeEnvironment(client_id, client_secret, is_sandbox=False, cache_path=CACHE_DIR)
    setDigikeyLogging(True)
    configure_handler_settings(
        query_product_limit=query_product_limit,
        specific_query_limit=specific_query_limit,
    )
    logger.info(
        f"Configured limits: report_product_limit={report_product_limit}, "
        f"query_product_limit={query_product_limit}, specific_query_limit={specific_query_limit}"
    )

    # Load and filter BOM entries
    entries = load_bom(BOM_FILE)
    logger.info(f"Loaded {len(entries)} BOM entries from {BOM_FILE}")

    active_entries = [e for e in entries if not should_skip(e)]
    skipped = len(entries) - len(active_entries)
    logger.info(f"Processing {len(active_entries)} entries ({skipped} skipped)")

    # Process each entry through its handler
    results: list[dict] = []

    for entry in active_entries:
        ref = entry.get("Reference", "???")
        handler = get_handler(entry)
        logger.info(f"[{ref}] → {handler.__class__.__name__}")

        try:
            search_result = handler.search(entry)
            results.append(result_to_dict(search_result, report_product_limit))
            n = len(search_result.matched_products)
            logger.success(f"[{ref}] found {n} matching product(s)")
        except Exception as e:
            logger.error(f"[{ref}] handler error: {e}")
            results.append({
                "references": ref,
                "error": str(e),
            })

    # Write output
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, default=str)

    logger.success(f"Results written to {OUTPUT_FILE} ({len(results)} entries)")

    # Run formatter
    subprocess.run([sys.executable, "formatter.py"], check=False)


if __name__ == "__main__":
    main()
