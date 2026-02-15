from loguru import logger


def _find_header_key(header_vals: list[str], key: str) -> str | None:
    """Return the actual header key matching *key* (case-insensitive)."""
    lowered = key.strip().lower()
    for header in header_vals:
        if header.strip().lower() == lowered:
            return header
    return None


def _find_header_key_from_aliases(header_vals: list[str], aliases: list[str]) -> str | None:
    """Return the first matching header for any alias (case-insensitive)."""
    for alias in aliases:
        found = _find_header_key(header_vals, alias)
        if found:
            return found
    return None

def safeSplit(inp: str, delim: str=',', comment: str = '"') -> list[str]:
    ret = []

    lastIdx = 0
    inComment = False
    for idx, char in enumerate(inp):
        if char == comment:
            inComment = not inComment
        
        if char == delim and not inComment:
            ret.append(inp[lastIdx:idx])
            lastIdx = idx
    
    ret.append(inp[lastIdx:len(inp)])

    return ret

def parseData(header: str, inp: list[str], delim: str = ',', attrs: list[str] = ["Reference", "Qty", "Value", "DNP", "Footprint", "voltage", "Description"]) -> list[dict]:

    headerVals = [x.strip('"\n') for x in header.split(delim)]
    logger.info(f"Header values: {headerVals}")

    ret = []

    try:
        required_attr_map: dict[str, str] = {}
        for attr in attrs:
            header_key = _find_header_key(headerVals, attr)
            if not header_key:
                raise ValueError(f"Missing required BOM column: {attr}")
            required_attr_map[attr] = header_key
    except Exception as e:
        logger.error(f"failed to parse all data attributes from header!")
        logger.error(e)
        raise e

    optional_attr_map: dict[str, str] = {}
    optional_aliases: dict[str, list[str]] = {
        "wattage": ["wattage", "power", "power rating"],
        "datasheet_link": ["datasheet", "datasheet link", "datasheet url"],
        "manufacturer_part_number": [
            "manufacturer part number",
            "manufacturer_part_number",
            "mfr part number",
            "mfr pn",
            "mpn",
            "part number",
        ],
        "source_link": ["source link", "source", "source url", "link", "url"],
    }

    for canonical_key, aliases in optional_aliases.items():
        header_key = _find_header_key_from_aliases(headerVals, aliases)
        if header_key:
            optional_attr_map[canonical_key] = header_key
    
    for line in inp:

        line = safeSplit(line, delim)

        if len(line) != len(headerVals):
            logger.error(f"Row value counts are not the same as header item counts! ({len(line)} != {len(headerVals)})")
            logger.info(f"Row value: {line}")
            continue
    
        selected_attr_map = required_attr_map | optional_attr_map
        entry = {
            out_key: line[headerVals.index(header_key)].strip('"\n,')
            for out_key, header_key in selected_attr_map.items()
        }
        # for attrIdx in attrIdxs: entry[headerVals[attrIdx]] = line[attrIdx]

        ret.append(entry)

    return ret

def fixValue(ref: str, val: str) -> str:

    def extractNum(inp: str) -> float:
        idx0 = 0
        while not inp[idx0].isnumeric(): idx0 += 1
        idx1 = len(inp)
        
        while not inp[idx0:idx1].isnumeric():
            idx1 -= 1
            if idx1 < idx0: raise ValueError("No number is present!")
        
        return float(inp[idx0:idx1])

    if 'C' in ref:

        # Capacitor
        scale = 1

        val = val.lower()
        if 'm' in val: scale = 1e-3
        elif 'u' in val: scale = 1e-6
        elif 'p' in val: scale = 1e-9
        elif 'n' in val: scale = 1e-12

        return f"{extractNum(val) * scale:.5g} Farad"

    elif 'R' in ref:

        # Resistor
        scale = 1

        val = val.lower()
        if 'k' in val: scale = 1e3
        elif 'm' in val: scale = 1e6
        
        return f"{extractNum(val) * scale:.5g} Ohm"
    
    logger.warning(f"Unable to parse value for ref:{ref} val:{val}")
    return val
