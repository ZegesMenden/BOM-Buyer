import os
from pathlib import Path
from loguru import logger
import logging
from typing import Optional

import digikey

from digikey.v4.api import keyword_search, product_details, batch_product_details, suggested_parts
from digikey.v4.productinformation import (
    KeywordRequest,
    KeywordResponse,
    FilterOptionsRequest,
    ParameterFilterRequest,
    ParametricCategory,
    FilterId,
    ProductDetails,
)
from digikey.v4.batchproductdetails import (
    BatchProductDetailsRequest,
    BatchProductDetailsResponse,
)

baselogger = logging.getLogger(__name__)
baselogger.setLevel(logging.DEBUG)

digikey_logger = logging.getLogger('digikey')
digikey_logger.setLevel(logging.DEBUG)

def initializeEnvironment(cliend_id: str, client_secret: str, is_sandbox: str|bool, cache_path: str):

    CACHE_DIR = Path(cache_path).absolute()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    os.environ['DIGIKEY_CLIENT_ID'] = cliend_id
    os.environ['DIGIKEY_CLIENT_SECRET'] = client_secret
    os.environ['DIGIKEY_CLIENT_SANDBOX'] = str(is_sandbox)
    os.environ['DIGIKEY_STORAGE_PATH'] = str(CACHE_DIR)

    logger.info("Initialized environment variables for digikey api")

def setDigikeyLogging(enabled: bool):
    """Enable or disable verbose DigiKey SDK logging.

    The project routes stdlib logging into Loguru (see `log_config.py`).
    To avoid duplicate output and to ensure logs reach the file sink,
    we only adjust levels/propagation here.
    """
    if enabled:
        baselogger.setLevel(logging.DEBUG)
        digikey_logger.setLevel(logging.DEBUG)
        baselogger.propagate = True
        digikey_logger.propagate = True
        # Also crank up common HTTP libraries.
        logging.getLogger("urllib3").setLevel(logging.DEBUG)
        logging.getLogger("requests").setLevel(logging.DEBUG)
        logging.getLogger("urllib3").propagate = True
        logging.getLogger("requests").propagate = True
    else:
        # Keep them from spamming when disabled.
        baselogger.setLevel(logging.INFO)
        digikey_logger.setLevel(logging.INFO)

def keywordSearch(
    keywords: str,
    limit: int = 10,
    offset: int = 0,
    manufacturer_ids: Optional[list[int]] = None,
    category_ids: Optional[list[int]] = None,
    minimum_quantity: Optional[int] = None,
    search_options: Optional[list[str]] = None,
) -> KeywordResponse:
    """Search for parts on DigiKey using keywords.

    Args:
        keywords: Search string — can be a description, partial part number,
            manufacturer part number, or DigiKey part number (up to 250 chars).
        limit: Number of products to return (1–50, default 10).
        offset: Starting index for pagination.
        manufacturer_ids: Optional list of manufacturer IDs to filter by.
        category_ids: Optional list of category IDs to filter by.
        minimum_quantity: Optional minimum quantity available filter.
        search_options: Optional list of search option strings
            (e.g. ["InStock", "RoHSCompliant"]).

    Returns:
        KeywordResponse containing products, products_count, exact_matches,
        filter_options, and applied_parametric_filters_dto.
    """
    filter_opts = None
    if any([manufacturer_ids, category_ids, minimum_quantity, search_options]):
        filter_opts = FilterOptionsRequest(
            manufacturer_filter=[FilterId(id=mid) for mid in manufacturer_ids] if manufacturer_ids else None,
            category_filter=[FilterId(id=cid) for cid in category_ids] if category_ids else None,
            minimum_quantity_available=minimum_quantity,
            search_options=search_options,
        )

    request = KeywordRequest(
        keywords=keywords,
        limit=limit,
        offset=offset,
        filter_options_request=filter_opts,
    )

    logger.info(f"Keyword search for: '{keywords}' (limit={limit}, offset={offset})")
    result: KeywordResponse = keyword_search(body=request)
    logger.info(f"Found {result.products_count} products")
    return result

def parametricSearch(
    keywords: str,
    parameter_filters: list[dict],
    category_id: Optional[int] = None,
    limit: int = 10,
    offset: int = 0,
    manufacturer_ids: Optional[list[int]] = None,
    minimum_quantity: Optional[int] = None,
    search_options: Optional[list[str]] = None,
) -> KeywordResponse:
    """Search for parts on DigiKey using parametric (parameter-based) filters.

    Parametric filters let you narrow results by specific part parameters
    such as resistance, capacitance, voltage rating, package size, etc.
    Parameter IDs and value IDs can be discovered from a prior keyword search
    response's ``filter_options.parametric_filters``.

    Args:
        keywords: Search string to combine with parametric filters.
        parameter_filters: List of parameter filter dicts, each with:
            - ``"parameter_id"``: int — the parameter to filter on.
            - ``"values"``: list[int] — value IDs to include for that parameter.
            Example::

                [
                    {"parameter_id": 2085, "values": [411896]},   # e.g. Resistance = 10kΩ
                    {"parameter_id": 252, "values": [7, 25]},     # e.g. Package = 0402, 0603
                ]
        category_id: Optional category ID to restrict the parameter search to.
        limit: Number of products to return (1–50, default 10).
        offset: Starting index for pagination.
        manufacturer_ids: Optional list of manufacturer IDs to filter by.
        minimum_quantity: Optional minimum quantity available filter.
        search_options: Optional list of search option strings.

    Returns:
        KeywordResponse containing matching products and filter metadata.
    """
    parametric_categories = []
    for pf in parameter_filters:
        param_id = pf["parameter_id"]
        value_ids = pf["values"]
        parametric_categories.append(
            ParametricCategory(
                parameter_id=param_id,
                filter_values=[FilterId(id=vid) for vid in value_ids],
            )
        )

    param_filter_req = ParameterFilterRequest(
        category_filter=FilterId(id=category_id) if category_id else None,
        parameter_filters=parametric_categories,
    )

    filter_opts = FilterOptionsRequest(
        manufacturer_filter=[FilterId(id=mid) for mid in manufacturer_ids] if manufacturer_ids else None,
        minimum_quantity_available=minimum_quantity,
        parameter_filter_request=param_filter_req,
        search_options=search_options,
    )

    request = KeywordRequest(
        keywords=keywords,
        limit=limit,
        offset=offset,
        filter_options_request=filter_opts,
    )

    logger.info(f"Parametric search for: '{keywords}' with {len(parameter_filters)} parameter filter(s)")
    result: KeywordResponse = keyword_search(body=request)
    logger.info(f"Found {result.products_count} products")
    return result

def getProductDetails(part_number: str) -> ProductDetails:
    """Retrieve detailed product information for a single part.

    Args:
        part_number: A DigiKey part number or manufacturer part number.

    Returns:
        ProductDetails with full pricing, parameters, datasheets, etc.
    """
    logger.info(f"Getting product details for: '{part_number}'")
    result: ProductDetails = product_details(part_number)
    return result

def batchProductDetails(part_numbers: list[str]) -> BatchProductDetailsResponse:
    """Retrieve product details for multiple parts in a single request.

    Args:
        part_numbers: List of DigiKey or manufacturer part numbers.

    Returns:
        BatchProductDetailsResponse containing details for each requested part.
    """
    request = BatchProductDetailsRequest(products=part_numbers)
    logger.info(f"Batch product details for {len(part_numbers)} part(s)")
    result: BatchProductDetailsResponse = batch_product_details(body=request)
    return result

def getSuggestedParts(part_number: str) -> ProductDetails:
    """Retrieve product details and two suggested alternative products.

    Works best with a DigiKey part number. Some manufacturer part numbers
    may conflict with unrelated parts and return incorrect results.

    Args:
        part_number: The part to look up suggestions for.

    Returns:
        ProductDetails including suggested alternative products.
    """
    logger.info(f"Getting suggested parts for: '{part_number}'")
    result: ProductDetails = suggested_parts(part_number)
    return result
