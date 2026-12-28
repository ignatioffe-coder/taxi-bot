"""Offline exact lookup against the public Moscow pilot address extract."""
import json
import re
from functools import lru_cache
from pathlib import Path

from districts import MOSCOW_DISTRICTS

_ADDRESS = re.compile(r"^([^,;:\n]{3,100}),\s*(?:д(?:ом)?\.?\s*)?(\d{1,4}[а-яa-z]?(?:/\d{1,4}[а-яa-z]?)?(?:\s*(?:к(?:орп(?:ус)?)?\.?|с(?:тр(?:оение)?)?\.?)\s*\d{1,3}[а-яa-z]?)?)$", re.I)
_STREET_TYPES = (
    (r"(?:пр-т|просп\.?|проспект)", "проспект"),
    (r"(?:ул\.?|улица)", "улица"),
    (r"(?:пер\.?|переулок)", "переулок"),
    (r"(?:ш\.?|шоссе)", "шоссе"),
)


def address_key(value):
    if not isinstance(value, str):
        return None
    match = _ADDRESS.fullmatch(" ".join(value.casefold().replace("ё", "е").split()))
    if not match:
        return None
    street, number = match.groups()
    for prefix, canonical in _STREET_TYPES:
        street = re.sub(rf"^{prefix}\s+(.+)$", rf"\1 {canonical}", street)
        street = re.sub(rf"\s+{prefix}$", f" {canonical}", street)
    number = re.sub(r"(?:корпус|корп\.?|к\.)", "к", number)
    number = re.sub(r"(?:строение|стр\.?|с\.)", "с", number)
    return f"{street.strip()},{number.replace(' ', '')}"


@lru_cache(maxsize=1)
def _addresses():
    path = Path(__file__).with_name("data") / "moscow_pickup_pilot.json"
    return json.loads(path.read_text(encoding="utf-8"))["addresses"]


def lookup_district(value):
    district = _addresses().get(key) if (key := address_key(value)) else None
    return district if district in MOSCOW_DISTRICTS else None
