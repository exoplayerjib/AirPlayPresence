from __future__ import annotations

import logging
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from .constants import BUTTON_URL_LIMIT, FIELD_LIMIT

log = logging.getLogger("airplay-presence")

def clean_value(raw: str) -> str:
    return "".join(ch for ch in raw if unicodedata.category(ch) != "Cf").strip()


def valid_button_url(url: str | None) -> bool:
    """Discord only accepts http(s) button links with a real host."""
    value = (url or "").strip()
    if not value or len(value) > BUTTON_URL_LIMIT:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def clip(value: str | None) -> str | None:
    value = (value or "").strip()
    if len(value) < 2:
        return None
    return value[:FIELD_LIMIT]


def parse_metadata(path: Path, retries: int = 3, delay: float = 0.25) -> dict | None:
    for attempt in range(retries):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log.warning("cannot read %s (%s), retry %d/%d", path, exc, attempt + 1, retries)
            time.sleep(delay)
            continue
        fields: dict[str, str] = {}
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                fields[key.strip().lower()] = clean_value(value)
        return fields
    log.error("giving up on %s for now", path)
    return None
