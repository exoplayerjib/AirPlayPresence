from __future__ import annotations

import time
from urllib.parse import quote_plus

from pypresence import ActivityType

from ..constants import (
    ACTIVITY_TYPE_MAP,
    APPLE_MUSIC,
    APPLE_MUSIC_TEXT,
    BUTTON_LABEL_LIMIT,
    BUTTON_MAX_COUNT,
    BUTTON_TOKEN_KEYS,
    BUTTON_TOKEN_RE,
    CUSTOM_PREFIX,
    SLOTS,
    STATUS_DISPLAY_MAP,
)
from ..utils import clean_value, clip, valid_button_url


def slot_value(field: str | None, meta: dict) -> str | None:
    """Resolve one presence slot from the config field mapping."""
    if not field or field == "none":
        return None
    if field == APPLE_MUSIC:
        value = clip(APPLE_MUSIC_TEXT)
    elif field.startswith(CUSTOM_PREFIX):
        value = clip(clean_value(field[len(CUSTOM_PREFIX):]))
    else:
        value = clip(meta.get(field))
    return value or None


def _expand_tokens(template: str, meta: dict | None, url_encode: bool = False) -> str:
    """Substitute {title}/{artist}/... tokens; unknown braces stay literal."""
    if not template:
        return ""

    def replace(match) -> str:
        name = match.group(1).strip().lower().replace(" ", "_")
        key = BUTTON_TOKEN_KEYS.get(name)
        if key is None:
            return match.group(0)
        value = str((meta or {}).get(key) or "")
        return quote_plus(value) if url_encode else value

    return BUTTON_TOKEN_RE.sub(replace, template)


def _has_token(template: str) -> bool:
    return any(
        match.group(1).strip().lower().replace(" ", "_") in BUTTON_TOKEN_KEYS
        for match in BUTTON_TOKEN_RE.finditer(template or "")
    )


def resolve_button(
    slot: dict,
    meta: dict | None,
    for_idle: bool = False,
) -> tuple[dict | None, str]:
    """Resolve one configured button to Discord's ``{label, url}`` form."""
    if not isinstance(slot, dict) or not slot.get("enabled"):
        return None, "off"
    label = str(slot.get("label") or "")
    url = str(slot.get("url") or "")
    if not label.strip():
        return None, "missing label"
    if not url.strip():
        return None, "missing URL"
    if for_idle and (_has_token(label) or _has_token(url)):
        return None, "needs a track"
    text = clean_value(_expand_tokens(label, meta))[:BUTTON_LABEL_LIMIT].strip()
    if not text:
        return None, "missing label"
    link = _expand_tokens(url, meta, url_encode=True).strip()
    if not valid_button_url(link):
        return None, "URL must be http(s)"
    return {"label": text, "url": link}, "ok"


def resolve_buttons(
    mapping: dict | None,
    meta: dict | None,
    for_idle: bool = False,
) -> list[dict]:
    """The buttons Discord should receive for this payload (possibly empty)."""
    if not mapping or not mapping.get("buttons_enabled"):
        return []
    if for_idle:
        if not mapping.get("buttons_on_idle"):
            return []
    elif not mapping.get("buttons_on_music"):
        return []
    out: list[dict] = []
    for slot in (mapping.get("buttons") or [])[:BUTTON_MAX_COUNT]:
        button, _reason = resolve_button(slot, meta, for_idle=for_idle)
        if button is not None:
            out.append(button)
    return out[:BUTTON_MAX_COUNT]


def build_payload(
    meta: dict,
    image_url: str | None,
    progress: tuple[float, float] | None,
    mapping: dict,
    now: float | None = None,
) -> dict:
    payload: dict = {"activity_type": ActivityType.LISTENING}
    for slot in SLOTS:
        value = slot_value(mapping.get(slot), meta)
        if value:
            payload[slot] = value
    if image_url:
        payload["large_image"] = image_url
    else:
        payload.pop("large_text", None)
    display = mapping.get("status_display")
    if display not in payload:
        display = "name"
    payload["status_display_type"] = STATUS_DISPLAY_MAP[display]
    if progress and progress[1] > 0:
        position, duration = progress
        ts = int(time.time() if now is None else now)
        payload["start"] = ts - int(position)
        if duration > position:
            payload["end"] = ts + int(duration - position)
    buttons = resolve_buttons(mapping, meta)
    if buttons:
        payload["buttons"] = buttons
    return payload


def build_idle_payload(
    idle: dict,
    image: str | None,
    idle_since: float | None,
    mapping: dict | None = None,
) -> dict:
    """Build the custom presence shown while idle, paused, or pre-tunnel."""
    payload: dict = {
        "activity_type": ACTIVITY_TYPE_MAP.get(
            str(idle.get("activity_type") or ""), ACTIVITY_TYPE_MAP["listening"]
        )
    }
    for slot in ("name", "details", "state"):
        value = clip(clean_value(str(idle.get(slot) or "")))
        if value:
            payload[slot] = value
    if image:
        payload["large_image"] = image
        value = clip(clean_value(str(idle.get("large_text") or "")))
        if value:
            payload["large_text"] = value
    display = idle.get("status_display")
    if display not in payload:
        display = next((slot for slot in ("name", "details", "state") if slot in payload), "name")
    payload["status_display_type"] = STATUS_DISPLAY_MAP[display]
    if idle.get("show_timer") and idle_since is not None:
        payload["start"] = int(idle_since)
    buttons = resolve_buttons(mapping, None, for_idle=True)
    if buttons:
        payload["buttons"] = buttons
    return payload
