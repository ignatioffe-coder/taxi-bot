"""Offline exact lookup against the public Moscow pilot address extract."""
import gzip
import json
import re
from functools import lru_cache
from pathlib import Path

from districts import MOSCOW_DISTRICTS

# Building suffixes are often recognized as Latin c/k by OCR. Accept
# them only in the building-number grammar, never in the street or recipient.
_ADDRESS = re.compile(r"^([^,;:\n]{3,100}),\s*(?:(?:д(?:ом)?|вл(?:адение)?)\.?\s*)?(\d{1,4}[а-яa-z]?(?:/\d{1,4}[а-яa-z]?)?(?:(?:\s*,)?\s*(?:[кk](?:орп(?:ус)?)?\.?|[сc](?:тр(?:оение)?)?\.?)\s*\d{1,3}[а-яa-z]?)?)$", re.I)

# Public municipal address supplement; source: Moscow official registry,
# annex 4, p.493, row 36421 (владение 6, строение 3; ЗАО, Раменки).
# https://www.mos.ru/upload/documents/files/1934/Prilojenie_4.pdf#page=493
# This is a public address reference, not a customer's order or destination.
_PUBLIC_PICKUP_ADDRESSES = {"вернадского проспект,6с3": "Раменки"}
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
    number = re.sub(r"(?:корпус|корп\.?|[кk]\.?(?=\s*\d))", "к", number)
    number = re.sub(r"(?:строение|стр\.?|[сc]\.?(?=\s*\d))", "с", number)
    return f"{street.strip()},{number.replace(' ', '').replace(',', '')}"


@lru_cache(maxsize=1)
def _addresses():
    path = Path(__file__).resolve().parent / "resources" / "pickup" / "moscow_pickup_index.json.gz"
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        data = json.load(stream)
    return data["addresses"], frozenset(data["ambiguous"])


def address_index_count():
    addresses, _ = _addresses()
    return len(addresses.keys() | _PUBLIC_PICKUP_ADDRESSES.keys())


def resolve_address(value):
    key = address_key(value)
    if not key:
        return None, "no_house"
    try:
        addresses, ambiguous = _addresses()
    except (OSError, ValueError, KeyError, EOFError):
        return None, "index_unavailable"
    if key in ambiguous:
        return None, "conflict"
    district = addresses.get(key)
    public = _PUBLIC_PICKUP_ADDRESSES.get(key)
    if district and public and district != public:
        return None, "conflict"
    district = district or public
    if district in MOSCOW_DISTRICTS:
        return district, "resolved"
    return None, "not_indexed"
