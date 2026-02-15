"""
Modular part handler system for BOM ordering.

Each part type (resistor, capacitor, IC, etc.) gets its own handler class
that inherits from PartHandler. To add support for a new part type:

1. Create a new class inheriting from PartHandler.
2. Implement `can_handle(entry)` to return True for matching BOM entries.
3. Implement `search(entry)` to return DigiKey search results.
4. Register the handler in HANDLER_REGISTRY at the bottom of this file.
"""

from __future__ import annotations

import re
import math
from urllib.parse import parse_qs, urlparse
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

from dkinterface import keywordSearch, parametricSearch
from digikey.v4.productinformation import KeywordResponse


DEFAULT_REPORT_PRODUCT_LIMIT = 10
DEFAULT_QUERY_PRODUCT_LIMIT = 25
DEFAULT_SPECIFIC_QUERY_LIMIT = 8


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Map KiCad footprint package codes to DigiKey-style package/case labels.
FOOTPRINT_PACKAGE_MAP: dict[str, str] = {
    "0402": "0402",
    "0603": "0603",
    "0805": "0805",
    "1206": "1206",
    "1210": "1210",
    "2010": "2010",
    "2512": "2512",
}


def extract_package_from_footprint(footprint: str) -> Optional[str]:
    """Pull the imperial package size (e.g. '0402') from a KiCad footprint string.

    Handles formats like ``Resistor_SMD:R_0402_1005Metric`` or
    ``Capacitor_SMD:C_0805_2012Metric``.
    """
    match = re.search(r"(\d{4})_\d{4}Metric", footprint)
    if match:
        code = match.group(1)
        return FOOTPRINT_PACKAGE_MAP.get(code, code)
    return None


def parse_value_and_unit(raw_value: str, ref_prefix: str) -> tuple[float, str]:
    """Parse a component value string into (numeric_value, unit_string).

    For resistors: ``"10k"`` → ``(10000.0, "Ohm")``
    For capacitors: ``"100n"`` → ``(1e-7, "Farad")``

    Returns (0.0, "") if parsing fails.
    """
    raw = raw_value.strip().lower()

    if ref_prefix == "R":
        # Resistor
        multipliers = {"m": 1e6, "k": 1e3}
        multiplier = 1.0
        for suffix, mult in multipliers.items():
            if suffix in raw:
                multiplier = mult
                raw = raw.replace(suffix, "")
                break
        try:
            return float(raw) * multiplier, "Ohm"
        except ValueError:
            return 0.0, ""

    elif ref_prefix == "C":
        # Capacitor
        multipliers = {"mf": 1e-3, "uf": 1e-6, "nf": 1e-9, "pf": 1e-12,
                        "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12,
                        "µ": 1e-6}
        multiplier = 1.0
        for suffix, mult in multipliers.items():
            if suffix in raw:
                multiplier = mult
                raw = raw.replace(suffix, "").replace("f", "")
                break
        try:
            return float(raw) * multiplier, "Farad"
        except ValueError:
            return 0.0, ""

    return 0.0, ""


def parse_power_watts(raw_power: str) -> float:
    """Parse a power rating string into watts.

    Supports values like ``"0.25"``, ``"1/4W"``, ``"250mW"``.
    Returns 0.0 when parsing fails.
    """
    if not raw_power:
        return 0.0

    raw = raw_power.strip().lower().replace(" ", "")
    multiplier = 1.0

    if "mw" in raw:
        multiplier = 1e-3
        raw = raw.replace("mw", "")
    else:
        raw = raw.replace("w", "")

    try:
        if "/" in raw:
            num_str, den_str = raw.split("/", 1)
            return (float(num_str) / float(den_str)) * multiplier
        return float(raw) * multiplier
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


def parse_voltage_volts(raw_voltage: str) -> float:
    """Parse a voltage rating string into volts."""
    if not raw_voltage:
        return 0.0
    try:
        cleaned = re.sub(r"[^\d.]", "", raw_voltage)
        return float(cleaned) if cleaned else 0.0
    except (ValueError, TypeError):
        return 0.0


def format_resistance(ohms: float) -> str:
    """Format a resistance value into a DigiKey-friendly search string.

    Examples: ``10000.0`` → ``"10 kOhms"``, ``4700000.0`` → ``"4.7 MOhms"``
    """
    if ohms >= 1e6:
        val = ohms / 1e6
        return f"{val:g} MOhms"
    elif ohms >= 1e3:
        val = ohms / 1e3
        return f"{val:g} kOhms"
    else:
        return f"{ohms:g} Ohms"


def format_capacitance(farads: float) -> str:
    """Format a capacitance value into a DigiKey-friendly search string.

    Uses ``uF`` instead of ``µF`` for search compatibility.
    Examples: ``1e-6`` → ``"1 uF"``, ``100e-12`` → ``"100 pF"``
    """
    if farads >= 1e-3:
        val = farads / 1e-3
        return f"{val:g} mF"
    elif farads >= 1e-6:
        val = farads / 1e-6
        return f"{val:g} uF"
    elif farads >= 1e-9:
        val = farads / 1e-9
        return f"{val:g} nF"
    else:
        val = farads / 1e-12
        return f"{val:g} pF"


def get_ref_prefix(reference: str) -> str:
    """Extract the alphabetic prefix from a reference designator.

    ``"R14,R17"`` → ``"R"``,  ``"C1,C11"`` → ``"C"``,  ``"IC1"`` → ``"IC"``
    """
    first_ref = reference.split(",")[0].strip()
    prefix = ""
    for ch in first_ref:
        if ch.isalpha():
            prefix += ch
        else:
            break
    return prefix


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class PartSearchResult:
    """Container for information about a single BOM entry and its results."""
    references: str
    quantity: int
    value: str
    description: str
    footprint: str
    voltage: str
    part_type: str
    search_keywords: str = ""
    numeric_value: float = 0.0
    unit: str = ""
    package: Optional[str] = None
    required_voltage_rating: float = 0.0
    required_power_rating: float = 0.0
    digikey_results: Optional[KeywordResponse] = None
    matched_products: list = field(default_factory=list)
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Abstract handler
# ---------------------------------------------------------------------------

class PartHandler(ABC):
    """Base class for all part-type handlers.

    Subclass this and implement ``can_handle`` and ``search`` to add support
    for a new component type.
    """

    QUERY_PRODUCT_LIMIT: int = DEFAULT_QUERY_PRODUCT_LIMIT
    SPECIFIC_QUERY_LIMIT: int = DEFAULT_SPECIFIC_QUERY_LIMIT
    _QUERY_CACHE: dict[tuple[str, int], KeywordResponse] = {}

    @abstractmethod
    def can_handle(self, entry: dict) -> bool:
        """Return True if this handler should process the given BOM entry.

        ``entry`` keys match the BOM CSV columns:
        Reference, Qty, Value, DNP, Footprint, voltage, Description
        """
        ...

    @abstractmethod
    def search(self, entry: dict) -> PartSearchResult:
        """Search DigiKey for a suitable part matching this BOM entry.

        Should return a ``PartSearchResult`` populated with search information
        and any matching products.
        """
        ...

    def _base_result(self, entry: dict, part_type: str) -> PartSearchResult:
        """Build a PartSearchResult pre-filled with common BOM fields."""
        return PartSearchResult(
            references=entry.get("Reference", ""),
            quantity=int(entry.get("Qty", "1")),
            value=entry.get("Value", ""),
            description=entry.get("Description", ""),
            footprint=entry.get("Footprint", ""),
            voltage=entry.get("voltage", ""),
            part_type=part_type,
        )

    def _cached_keyword_search(self, keywords: str, limit: int) -> KeywordResponse:
        """Memoized keyword search to reduce duplicate DigiKey queries."""
        key = (keywords, limit)
        cached = self._QUERY_CACHE.get(key)
        if cached is not None:
            logger.debug(f"Cache hit for keyword search: '{keywords}' (limit={limit})")
            return cached

        response = keywordSearch(keywords, limit=limit)
        self._QUERY_CACHE[key] = response
        return response

    def _obj_field(self, obj, *names, default=None):
        for name in names:
            if isinstance(obj, dict) and name in obj:
                return obj.get(name)
            if hasattr(obj, name):
                return getattr(obj, name)
        return default

    def _norm(self, value: str) -> str:
        return re.sub(r"\s+", "", str(value or "").lower())

    def _find_parametric_filters(self, filter_options) -> list:
        filters = self._obj_field(
            filter_options,
            "parametric_filters",
            "parametricFilters",
            "parametric_filter_options",
            "parametric_filters_dto",
            "parametricFiltersDto",
            default=[],
        )
        if filters:
            return list(filters or [])

        if filter_options is None:
            return []

        for attr in dir(filter_options):
            if attr.startswith("_"):
                continue
            try:
                value = getattr(filter_options, attr)
            except Exception:
                continue

            if not isinstance(value, list) or not value:
                continue

            first = value[0]
            param_id = self._obj_field(first, "parameter_id", "id")
            possible_values = self._obj_field(first, "filter_values", "values", default=None)
            if param_id is not None and possible_values is not None:
                logger.debug(f"Detected parametric filters from filter_options.{attr}")
                return value

        return []

    def _build_parametric_filter_request(
        self,
        *,
        filter_options,
        criteria: list[tuple[list[str], list[str]]],
    ) -> list[dict] | None:
        """Build DigiKey parametric filter payload from desired criteria.

        Returns None if not all criteria can be mapped, so callers can fallback.
        """
        parametric_filters = self._find_parametric_filters(filter_options)
        if not parametric_filters:
            return None

        used_param_ids: set[int] = set()
        request_filters: list[dict] = []

        for param_name_keywords, value_tokens in criteria:
            required_tokens = [self._norm(token) for token in value_tokens if token]
            if not required_tokens:
                continue

            matched_param = None
            matched_value_ids: list[int] = []

            for param in parametric_filters:
                param_id = self._obj_field(param, "parameter_id", "id")
                if param_id is None:
                    continue
                try:
                    param_id = int(param_id)
                except (TypeError, ValueError):
                    continue

                if param_id in used_param_ids:
                    continue

                param_name = str(
                    self._obj_field(param, "parameter_text", "name", "parameter_name", default="")
                ).lower()
                if not any(keyword in param_name for keyword in param_name_keywords):
                    continue

                values = self._obj_field(param, "filter_values", "values", default=[]) or []
                collected_ids: list[int] = []
                for value in values:
                    value_id = self._obj_field(value, "id", "value_id")
                    if value_id is None:
                        continue
                    try:
                        value_id = int(value_id)
                    except (TypeError, ValueError):
                        continue

                    value_text = str(
                        self._obj_field(value, "value_name", "value_text", "name", "text", default="")
                    )
                    normalized_value = self._norm(value_text)

                    if any(token in normalized_value or normalized_value in token for token in required_tokens):
                        collected_ids.append(value_id)

                if collected_ids:
                    matched_param = param_id
                    matched_value_ids = collected_ids
                    break

            if matched_param is None or not matched_value_ids:
                return None

            used_param_ids.add(matched_param)
            request_filters.append(
                {
                    "parameter_id": matched_param,
                    "values": matched_value_ids,
                }
            )

        return request_filters if request_filters else None

    def _run_parametric_passive_search(
        self,
        *,
        keyword_seed: str,
        filter_options,
        criteria: list[tuple[list[str], list[str]]],
        limit: int,
    ) -> Optional[KeywordResponse]:
        param_filters = self._build_parametric_filter_request(
            filter_options=filter_options,
            criteria=criteria,
        )
        if not param_filters:
            logger.debug(f"Parametric filters unavailable for '{keyword_seed}', using keyword fallback")
            return None

        logger.info(f"Parametric search enabled for '{keyword_seed}' with {len(param_filters)} filter(s)")
        return parametricSearch(keyword_seed, parameter_filters=param_filters, limit=limit)

    def _is_marketplace_part(self, product) -> bool:
        """Best-effort detection of marketplace listings from SDK fields."""
        bool_like_fields = [
            "marketplace_product",
            "is_marketplace",
            "is_market_place",
            "market_place",
            "marketplace",
            "is_third_party",
        ]

        for field_name in bool_like_fields:
            value = getattr(product, field_name, None)
            if isinstance(value, bool) and value:
                return True
            if isinstance(value, str) and value.strip().lower() in {"true", "yes", "1"}:
                return True

        product_url = str(getattr(product, "product_url", "") or "").lower()
        if "marketplace" in product_url:
            return True

        seller_name = str(getattr(product, "seller", "") or getattr(product, "seller_name", "") or "").strip().lower()
        if seller_name and seller_name not in {"digikey", "digi-key", "digi key"}:
            return True

        return False

    def _is_in_stock_part(self, product) -> bool:
        """Return True when product is in stock (quantity unknown is treated as in stock)."""
        qty = getattr(product, "quantity_available", None)
        if qty is None:
            return True
        try:
            return int(qty) > 0
        except (ValueError, TypeError):
            return True

    def _sanitize_products(self, products: list) -> list:
        """Remove out-of-stock and marketplace products from candidate list."""
        sanitized = []
        for product in products or []:
            if not self._is_in_stock_part(product):
                continue
            if self._is_marketplace_part(product):
                continue
            sanitized.append(product)
        return sanitized

    def _extract_params(self, product) -> dict[str, str]:
        return {p.parameter_text: p.value_text for p in (product.parameters or [])}

    def _package_matches(self, params: dict[str, str], required_package: Optional[str]) -> bool:
        if not required_package:
            return True

        pkg = required_package.strip().lower()
        if not pkg:
            return True

        for key, value in params.items():
            key_l = key.lower()
            if "package" in key_l or "case" in key_l or "size" in key_l:
                if pkg in str(value).lower().replace(" ", ""):
                    return True

        return False

    def _resistance_matches(self, params: dict[str, str], required_ohms: float) -> bool:
        if required_ohms <= 0:
            return True

        resistance_value = ""
        for key, value in params.items():
            if "resistance" in key.lower():
                resistance_value = str(value)
                break

        if not resistance_value:
            return False

        parsed_ohms, unit = parse_value_and_unit(resistance_value, "R")
        if unit == "Ohm" and parsed_ohms > 0:
            if required_ohms == 0:
                return True
            return abs(parsed_ohms - required_ohms) / required_ohms <= 0.02

        formatted_required = format_resistance(required_ohms).lower().replace(" ", "")
        return formatted_required in resistance_value.lower().replace(" ", "")

    def _capacitance_matches(self, params: dict[str, str], required_farad: float) -> bool:
        if required_farad <= 0:
            return True

        capacitance_value = ""
        for key, value in params.items():
            if "capacitance" in key.lower():
                capacitance_value = str(value)
                break

        if not capacitance_value:
            return False

        parsed_farad, unit = parse_value_and_unit(capacitance_value, "C")
        if unit == "Farad" and parsed_farad > 0:
            if required_farad == 0:
                return True
            return abs(parsed_farad - required_farad) / required_farad <= 0.05

        formatted_required = format_capacitance(required_farad).lower().replace(" ", "")
        return formatted_required in capacitance_value.lower().replace(" ", "")

    def _extract_part_number_from_link(self, link: str) -> str:
        """Best-effort extraction of an MPN/part token from a URL."""
        try:
            parsed = urlparse(link.strip())
        except Exception:
            return ""

        query_params = parse_qs(parsed.query)
        for key in ["mpn", "pn", "part", "partnumber", "part_number"]:
            values = query_params.get(key, [])
            if values and values[0].strip():
                return values[0].strip()

        path_tokens = [segment for segment in parsed.path.split("/") if segment]
        for segment in reversed(path_tokens):
            clean = re.sub(r"\.(pdf|html?|aspx?)$", "", segment, flags=re.IGNORECASE)
            token_match = re.search(r"[A-Za-z0-9][A-Za-z0-9._\-]{2,}", clean)
            if token_match:
                return token_match.group(0)

        return ""

    def _normalize_hint_text(self, value: str) -> str:
        """Normalize BOM hint text and drop common placeholder tokens."""
        cleaned = (value or "").strip()
        if not cleaned:
            return ""

        if cleaned.lower() in {"~", "-", "na", "n/a", "none", "null", "tbd", "unknown"}:
            return ""

        return cleaned

    def _is_meaningful_link_token(self, token: str) -> bool:
        """Return True for tokens that look like part numbers, not generic words."""
        text = (token or "").strip()
        if len(text) < 4:
            return False

        lowered = text.lower()
        if lowered in {"doc", "docs", "datasheet", "download", "product", "part"}:
            return False

        has_alpha = any(ch.isalpha() for ch in text)
        has_digit = any(ch.isdigit() for ch in text)
        if has_alpha and has_digit:
            return True

        return bool(re.search(r"[-_.]", text)) and len(text) >= 6

    def _specific_lookup_queries(
        self,
        entry: dict,
        *,
        prefer_value: bool = False,
        datasheet_only_backup: bool = False,
    ) -> list[tuple[str, str]]:
        """Return ordered [(query, source), ...] specific part hints."""
        candidates: list[tuple[str, str]] = []

        def add_candidate(query: str, source: str) -> None:
            q = (query or "").strip()
            if not q:
                return
            if any(existing_q.lower() == q.lower() for existing_q, _ in candidates):
                return
            candidates.append((q, source))

        if prefer_value:
            value_hint = self._normalize_hint_text(entry.get("Value", ""))
            if value_hint:
                add_candidate(value_hint, "value")

        manufacturer_pn = self._normalize_hint_text(entry.get("manufacturer_part_number", ""))
        if manufacturer_pn and not datasheet_only_backup:
            add_candidate(manufacturer_pn, "manufacturer part number")

        datasheet_link = self._normalize_hint_text(entry.get("datasheet_link", ""))
        if datasheet_link:
            extracted = self._extract_part_number_from_link(datasheet_link)
            if extracted and self._is_meaningful_link_token(extracted):
                add_candidate(extracted, "datasheet link")

        source_link = self._normalize_hint_text(entry.get("source_link", ""))
        if source_link and not datasheet_only_backup:
            extracted = self._extract_part_number_from_link(source_link)
            if extracted and self._is_meaningful_link_token(extracted):
                add_candidate(extracted, "source link")

        return candidates

    def _try_specific_part_search(
        self,
        entry: dict,
        result: PartSearchResult,
        *,
        prefer_value: bool = False,
        datasheet_only_backup: bool = False,
    ) -> bool:
        """Use specific BOM metadata to search exact part before auto-search logic."""
        candidates = self._specific_lookup_queries(
            entry,
            prefer_value=prefer_value,
            datasheet_only_backup=datasheet_only_backup,
        )
        if not candidates:
            return False

        last_response = None
        for idx, (query, source) in enumerate(candidates):
            result.search_keywords = query
            logger.info(f"Specific-part search via {source}: {query}")

            try:
                response = self._cached_keyword_search(query, limit=self.SPECIFIC_QUERY_LIMIT)
                last_response = response
                sanitized = self._sanitize_products(response.products or [])

                if sanitized:
                    result.digikey_results = response
                    result.matched_products = sanitized
                    return True

                has_backup = idx < len(candidates) - 1
                if has_backup:
                    logger.info("Specific-part query returned no matches; trying backup hint")
            except Exception as e:
                result.error = f"DigiKey search failed: {e}"
                logger.error(result.error)

        # No specific hint produced a match; keep the last response for debugging context.
        result.digikey_results = last_response
        result.matched_products = []

        return True


# ---------------------------------------------------------------------------
# Resistor handler
# ---------------------------------------------------------------------------

class ResistorHandler(PartHandler):
    """Find resistors on DigiKey matching value, package, and power rating.

    Power rating is calculated from the BOM voltage using P = V² / R.
    The handler searches for resistors rated at or above this wattage.
    """

    # Common power rating tiers in watts, ascending
    POWER_TIERS_W = [1/20, 1/16, 1/10, 1/8, 1/4, 1/3, 1/2, 3/4, 1.0]
    SEARCH_LIMIT: int = DEFAULT_QUERY_PRODUCT_LIMIT

    def can_handle(self, entry: dict) -> bool:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        return prefix == "R"

    def search(self, entry: dict) -> PartSearchResult:
        result = self._base_result(entry, "Resistor")
        if self._try_specific_part_search(entry, result):
            return result

        value_str = entry.get("Value", "")
        footprint = entry.get("Footprint", "")
        voltage_str = entry.get("voltage", "0")
        wattage_str = entry.get("wattage", "")

        # Parse value
        numeric_val, unit = parse_value_and_unit(value_str, "R")
        result.numeric_value = numeric_val
        result.unit = unit

        if numeric_val == 0:
            result.error = f"Could not parse resistor value: '{value_str}'"
            logger.warning(result.error)
            return result

        # Package
        package = extract_package_from_footprint(footprint)
        result.package = package

        # Voltage & power rating:
        # - If BOM provides wattage, use it directly as required rating.
        # - Otherwise calculate from voltage via P = V² / R and round up tier.
        voltage = float(voltage_str) if voltage_str else 0.0
        result.required_voltage_rating = voltage

        explicit_wattage = parse_power_watts(wattage_str)
        if explicit_wattage > 0:
            result.required_power_rating = explicit_wattage
        elif voltage > 0 and numeric_val > 0:
            power_w = (voltage ** 2) / numeric_val
            # Pick the next standard tier up
            selected_power = power_w
            for tier in self.POWER_TIERS_W:
                if tier >= power_w:
                    selected_power = tier
                    break
            result.required_power_rating = selected_power
        else:
            result.required_power_rating = 0.0

        # Build search string — value + package only.
        # Voltage & power ratings are enforced in _filter_products.
        resistance_str = format_resistance(numeric_val)
        keywords_parts = ["resistor", resistance_str]
        if package:
            keywords_parts.append(package)

        search_kw = " ".join(keywords_parts)
        result.search_keywords = search_kw

        logger.info(
            f"Resistor search: {search_kw} "
            f"(V>={voltage:g}V, P>={result.required_power_rating:g}W)"
        )

        try:
            response = self._cached_keyword_search(search_kw, limit=self.SEARCH_LIMIT)
            result.digikey_results = response

            parametric_response = self._run_parametric_passive_search(
                keyword_seed="resistor",
                filter_options=getattr(response, "filter_options", None),
                criteria=[
                    (["resistance"], [format_resistance(numeric_val), value_str]),
                    (["package", "size", "case"], [package or ""]),
                    (["voltage", "rated"], [f"{voltage:g}V"] if voltage > 0 else []),
                ],
                limit=self.SEARCH_LIMIT,
            )
            if parametric_response is not None and (parametric_response.products or []):
                response = parametric_response
                result.digikey_results = response
                logger.info("Using parametric resistor results as primary candidate set")

            # Filter products by voltage / power rating
            candidate_products = self._sanitize_products(response.products or [])
            if candidate_products:
                strict_matches = self._filter_products(
                    candidate_products,
                    min_voltage=result.required_voltage_rating,
                    min_power=result.required_power_rating,
                    required_ohms=numeric_val,
                    required_package=package,
                )
                result.matched_products = strict_matches

                if not result.matched_products and result.required_power_rating > 0:
                    voltage_only_matches = self._filter_products(
                        candidate_products,
                        min_voltage=result.required_voltage_rating,
                        min_power=0.0,
                        required_ohms=numeric_val,
                        required_package=package,
                    )
                    if voltage_only_matches:
                        logger.warning(
                            f"No strict resistor matches for {search_kw}; "
                            f"falling back to voltage-only filtering"
                        )
                        result.matched_products = voltage_only_matches

                if not result.matched_products and result.required_voltage_rating > 0:
                    power_only_matches = self._filter_products(
                        candidate_products,
                        min_voltage=0.0,
                        min_power=result.required_power_rating,
                        required_ohms=numeric_val,
                        required_package=package,
                    )
                    if power_only_matches:
                        logger.warning(
                            f"No resistor matches with voltage filter for {search_kw}; "
                            f"falling back to power-only filtering"
                        )
                        result.matched_products = power_only_matches

                if not result.matched_products:
                    value_package_only = self._filter_products(
                        candidate_products,
                        min_voltage=0.0,
                        min_power=0.0,
                        required_ohms=numeric_val,
                        required_package=package,
                    )
                    if value_package_only:
                        logger.warning(
                            f"No resistor matches with voltage/power constraints for {search_kw}; "
                            "falling back to value/package-only filtering"
                        )
                        result.matched_products = value_package_only

                if not result.matched_products:
                    logger.warning(
                        f"No resistor matches after filtering for {search_kw}; "
                        "keeping empty results (no value/package-correct candidates found)"
                    )

                logger.info(
                    f"Resistor filter kept {len(result.matched_products)}/{len(candidate_products)} "
                    f"results for {search_kw}"
                )
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result

    def _filter_products(
        self,
        products,
        *,
        min_voltage: float,
        min_power: float,
        required_ohms: float,
        required_package: Optional[str],
    ) -> list:
        """Filter returned products, keeping those that meet voltage/power needs."""
        suitable = []
        for product in products:
            params = self._extract_params(product)

            if not self._resistance_matches(params, required_ohms):
                continue

            if not self._package_matches(params, required_package):
                continue

            # Check voltage rating if available
            voltage_ok = True
            voltage_rating_str = params.get("Voltage - Rated", "")
            if min_voltage > 0 and voltage_rating_str:
                try:
                    rated_v = parse_voltage_volts(voltage_rating_str)
                    if rated_v < min_voltage:
                        voltage_ok = False
                except (ValueError, TypeError):
                    pass  # Can't parse, include it anyway

            # Check power rating if available
            power_ok = True
            power_rating_str = params.get("Power (Watts)", "")
            if min_power > 0 and power_rating_str:
                try:
                    rated_p = parse_power_watts(power_rating_str)
                    if rated_p < min_power:
                        power_ok = False
                except (ValueError, TypeError):
                    pass

            if voltage_ok and power_ok:
                suitable.append(product)

        return suitable


# ---------------------------------------------------------------------------
# Capacitor handler
# ---------------------------------------------------------------------------

class CapacitorHandler(PartHandler):
    """Find capacitors on DigiKey matching value, package, and voltage rating.

    The handler ensures the capacitor's voltage rating meets or exceeds the
    voltage specified in the BOM entry.
    """

    def can_handle(self, entry: dict) -> bool:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        return prefix == "C"

    SEARCH_LIMIT: int = DEFAULT_QUERY_PRODUCT_LIMIT

    def search(self, entry: dict) -> PartSearchResult:
        result = self._base_result(entry, "Capacitor")
        if self._try_specific_part_search(entry, result):
            return result

        value_str = entry.get("Value", "")
        footprint = entry.get("Footprint", "")
        voltage_str = entry.get("voltage", "0")

        # Parse value
        numeric_val, unit = parse_value_and_unit(value_str, "C")
        result.numeric_value = numeric_val
        result.unit = unit

        if numeric_val == 0:
            result.error = f"Could not parse capacitor value: '{value_str}'"
            logger.warning(result.error)
            return result

        # Package
        package = extract_package_from_footprint(footprint)
        result.package = package

        # Voltage rating
        voltage = float(voltage_str) if voltage_str else 0.0
        result.required_voltage_rating = voltage

        # Build search string — value + package only.
        # Voltage rating is enforced in _filter_products.
        cap_str = format_capacitance(numeric_val)
        keywords_parts = ["capacitor", cap_str]
        if package:
            keywords_parts.append(package)

        search_kw = " ".join(keywords_parts)
        result.search_keywords = search_kw

        logger.info(f"Capacitor search: {search_kw} (V>={voltage:g}V)")

        try:
            response = self._cached_keyword_search(search_kw, limit=self.SEARCH_LIMIT)
            result.digikey_results = response

            parametric_response = self._run_parametric_passive_search(
                keyword_seed="capacitor",
                filter_options=getattr(response, "filter_options", None),
                criteria=[
                    (["capacitance"], [format_capacitance(numeric_val), value_str]),
                    (["package", "size", "case"], [package or ""]),
                    (["voltage", "rated"], [f"{voltage:g}V"] if voltage > 0 else []),
                ],
                limit=self.SEARCH_LIMIT,
            )
            if parametric_response is not None and (parametric_response.products or []):
                response = parametric_response
                result.digikey_results = response
                logger.info("Using parametric capacitor results as primary candidate set")

            candidate_products = self._sanitize_products(response.products or [])
            if candidate_products:
                strict_matches = self._filter_products(
                    candidate_products,
                    min_voltage=result.required_voltage_rating,
                    required_farad=numeric_val,
                    required_package=package,
                )
                result.matched_products = strict_matches

                if not result.matched_products and result.required_voltage_rating > 0:
                    value_package_only = self._filter_products(
                        candidate_products,
                        min_voltage=0.0,
                        required_farad=numeric_val,
                        required_package=package,
                    )
                    if value_package_only:
                        logger.warning(
                            f"No capacitor matches after voltage filter for {search_kw}; "
                            "falling back to value/package-only filtering"
                        )
                        result.matched_products = value_package_only

                if not result.matched_products and result.required_voltage_rating > 0:
                    logger.warning(
                        f"No capacitor matches after voltage filter for {search_kw}; "
                        "keeping empty results (no value/package-correct candidates found)"
                    )

                logger.info(
                    f"Capacitor filter kept {len(result.matched_products)}/{len(candidate_products)} "
                    f"results for {search_kw}"
                )
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result

    def _filter_products(
        self,
        products,
        *,
        min_voltage: float,
        required_farad: float,
        required_package: Optional[str],
    ) -> list:
        """Keep only products whose voltage rating >= required voltage."""
        suitable = []
        for product in products:
            params = self._extract_params(product)

            if not self._capacitance_matches(params, required_farad):
                continue

            if not self._package_matches(params, required_package):
                continue

            voltage_ok = True
            voltage_rating_str = params.get("Voltage - Rated", "")
            if min_voltage > 0 and voltage_rating_str:
                try:
                    rated_v = parse_voltage_volts(voltage_rating_str)
                    if rated_v < min_voltage:
                        voltage_ok = False
                except (ValueError, TypeError):
                    pass

            if voltage_ok:
                suitable.append(product)

        return suitable


# ---------------------------------------------------------------------------
# Stub handlers — implement these to add IC / MOSFET / etc. support
# ---------------------------------------------------------------------------

class ICHandler(PartHandler):
    """Placeholder handler for ICs.

    Currently performs a simple keyword search using the part value
    (typically a manufacturer part number for ICs).
    Extend ``search()`` with parametric filtering as needed.
    """

    IC_PREFIXES = {"U", "IC"}

    def can_handle(self, entry: dict) -> bool:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        return prefix in self.IC_PREFIXES

    def search(self, entry: dict) -> PartSearchResult:
        result = self._base_result(entry, "IC")
        if self._try_specific_part_search(entry, result, prefer_value=True, datasheet_only_backup=True):
            return result

        mpn = entry.get("Value", "")
        result.search_keywords = mpn

        logger.info(f"IC search (MPN lookup): {mpn}")

        try:
            response = self._cached_keyword_search(mpn, limit=self.QUERY_PRODUCT_LIMIT)
            result.digikey_results = response
            result.matched_products = self._sanitize_products(response.products or [])
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result


class DiodeHandler(PartHandler):
    """Placeholder handler for diodes / Schottky diodes.

    Searches by manufacturer part number. Extend with voltage / current
    parametric filtering as needed.
    """

    DIODE_PREFIXES = {"D", "CR"}

    def can_handle(self, entry: dict) -> bool:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        return prefix in self.DIODE_PREFIXES

    def search(self, entry: dict) -> PartSearchResult:
        result = self._base_result(entry, "Diode")
        if self._try_specific_part_search(entry, result, prefer_value=True, datasheet_only_backup=True):
            return result

        mpn = entry.get("Value", "")
        result.search_keywords = mpn

        logger.info(f"Diode search (MPN lookup): {mpn}")

        try:
            response = self._cached_keyword_search(mpn, limit=self.QUERY_PRODUCT_LIMIT)
            result.digikey_results = response
            result.matched_products = self._sanitize_products(response.products or [])
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result


class MOSFETHandler(PartHandler):
    """Placeholder handler for MOSFETs / transistors.

    Searches by manufacturer part number. Extend with Vds, Rds(on), Id
    parametric filtering as needed.
    """

    MOSFET_PREFIXES = {"Q"}

    def can_handle(self, entry: dict) -> bool:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        return prefix in self.MOSFET_PREFIXES

    def search(self, entry: dict) -> PartSearchResult:
        result = self._base_result(entry, "MOSFET")
        if self._try_specific_part_search(entry, result, prefer_value=True, datasheet_only_backup=True):
            return result

        mpn = entry.get("Value", "")
        result.search_keywords = mpn

        logger.info(f"MOSFET search (MPN lookup): {mpn}")

        try:
            response = self._cached_keyword_search(mpn, limit=self.QUERY_PRODUCT_LIMIT)
            result.digikey_results = response
            result.matched_products = self._sanitize_products(response.products or [])
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result


class GenericHandler(PartHandler):
    """Catch-all handler for unrecognised part types.

    Performs a best-effort keyword search using the Value field.
    """

    def can_handle(self, entry: dict) -> bool:
        # Always matches — must be last in the registry
        return True

    def search(self, entry: dict) -> PartSearchResult:
        prefix = get_ref_prefix(entry.get("Reference", ""))
        result = self._base_result(entry, f"Generic ({prefix})")
        if self._try_specific_part_search(entry, result, prefer_value=True, datasheet_only_backup=True):
            return result

        mpn = entry.get("Value", "")
        result.search_keywords = mpn

        logger.info(f"Generic search for '{prefix}' ref: {mpn}")

        try:
            response = self._cached_keyword_search(mpn, limit=self.QUERY_PRODUCT_LIMIT)
            result.digikey_results = response
            result.matched_products = self._sanitize_products(response.products or [])
        except Exception as e:
            result.error = f"DigiKey search failed: {e}"
            logger.error(result.error)

        return result


# ---------------------------------------------------------------------------
# Handler registry — order matters! First matching handler wins.
# Add new handlers here *before* GenericHandler.
# ---------------------------------------------------------------------------

HANDLER_REGISTRY: list[PartHandler] = [
    ResistorHandler(),
    CapacitorHandler(),
    ICHandler(),
    DiodeHandler(),
    MOSFETHandler(),
    GenericHandler(),   # keep last
]


def configure_handler_settings(
    *,
    query_product_limit: int = DEFAULT_QUERY_PRODUCT_LIMIT,
    specific_query_limit: int = DEFAULT_SPECIFIC_QUERY_LIMIT,
) -> None:
    """Configure query sizing and reset per-run query cache."""
    safe_query_limit = max(1, int(query_product_limit))
    safe_specific_limit = max(1, int(specific_query_limit))

    PartHandler.QUERY_PRODUCT_LIMIT = safe_query_limit
    PartHandler.SPECIFIC_QUERY_LIMIT = safe_specific_limit
    PartHandler._QUERY_CACHE.clear()

    ResistorHandler.SEARCH_LIMIT = safe_query_limit
    CapacitorHandler.SEARCH_LIMIT = safe_query_limit


def get_handler(entry: dict) -> PartHandler:
    """Return the first handler in the registry that can handle *entry*."""
    for handler in HANDLER_REGISTRY:
        if handler.can_handle(entry):
            return handler
    # Should never happen since GenericHandler matches everything
    return GenericHandler()
