"""Personal observations from courier payout screenshots. Never adjusts cash totals."""

import math
import re

from screenshot_orders import BASE_LEVELS

_PERCENT = re.compile(r"(?<![\d.,])(-?\d{1,3}(?:[.,]\d{1,2})?)\s*(?:%|процент)", re.IGNORECASE)


def _percent(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 300:
        return float(value)
    return None


def snapshot(ocr_texts, parsed, level):
    """Capture OCR evidence before generic bonus classification can consume it."""
    totals, increments = set(), set()
    for text in ocr_texts:
        for line in text.lower().splitlines():
            match = _PERCENT.search(line)
            if not match:
                continue
            value = float(match[1].replace(",", "."))
            if "спрос" in line:
                increments.add(value)
            elif re.search(r"доплат|надбав|бонус", line) and not re.search(
                r"базов|уровн|бронз|серебр|золот|платин|проч|друг|персональн", line
            ):
                totals.add(value)
    base_from_ocr = _percent(parsed.get("base_level_bonus_percent"))
    profile_base = BASE_LEVELS.get(level or "", (None, None))[0]
    value = {
        "source": parsed.get("aggregator"),
        "ocr_source": parsed.get("aggregator"),
        "ocr_total_percent": next(iter(totals)) if len(totals) == 1 else None,
        "ocr_demand_percent": next(iter(increments)) if len(increments) == 1 else None,
        "ocr_conflict": len(totals) > 1 or len(increments) > 1,
        "ocr_total_candidates": sorted(totals) if len(totals) > 1 else [],
        "ocr_demand_candidates": sorted(increments) if len(increments) > 1 else [],
        "level": level if profile_base is not None else None,
        "snapshot_base": base_from_ocr if base_from_ocr is not None else profile_base,
        "snapshot_base_source": "ocr" if base_from_ocr is not None else "profile" if profile_base is not None else None,
        "base_override": None, "district": None,
    }
    return recalculate(value)


def recalculate(value, changes=None):
    value = dict(value)
    edits = (changes or {}).get("demand_context", {})
    if "district" in edits:
        value["district"] = edits["district"]
    if "base_override" in edits:
        value["base_override"] = edits["base_override"]
    if "source" in edits:
        value["source"] = edits["source"]
    total, explicit = value["ocr_total_percent"], value["ocr_demand_percent"]
    base = value["base_override"]
    if base is None:
        base = value["snapshot_base"]
    value.update(base_percent=base, base_source="manual" if value["base_override"] is not None
                 else value["snapshot_base_source"], demand_pp=None)
    if value["source"] != "yandex_pro":
        status = "unknown_source"
    elif value["ocr_conflict"] or any(item is not None and _percent(item) is None for item in (total, explicit)):
        status = "conflicting_ocr"
    elif total is None and explicit is None:
        status = "unknown_bonus"
    elif base is None:
        status = "unknown_base"
    elif total is not None and total < base:
        status = "below_base"
    elif explicit is not None and total is not None and abs(explicit - (total - base)) > 0.02:
        status = "conflicting_ocr"
    else:
        status = "valid"
        value["demand_pp"] = round(explicit if explicit is not None else total - base, 2)
    value["status"] = status
    return value
