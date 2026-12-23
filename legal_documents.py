"""Read owner-approved, versioned plain text from a private deployment directory."""

import json
from datetime import date
from pathlib import Path

import config

DOCUMENTS = ("terms", "privacy", "geolocation", "ocr", "marketing")
OPTIONAL_CONSENTS = ("geolocation", "ocr", "marketing")


def load_document(name: str) -> dict | None:
    if name not in DOCUMENTS or not config.LEGAL_DOCUMENTS_DIR:
        return None
    try:
        path = Path(config.LEGAL_DOCUMENTS_DIR) / f"{name}.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("approved") is not True:
            return None
        if not all(
            isinstance(document.get(key), str) and document[key].strip()
            for key in ("title", "version", "effective_date", "text")
        ):
            return None
        if date.fromisoformat(document["effective_date"]) > config.get_moscow_time().date():
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return document
