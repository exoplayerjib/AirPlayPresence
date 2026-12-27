from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from ..artwork.validation import idle_image_target
from ..constants import (
    ACTIVITY_TYPE_OPTIONS,
    DEFAULT_IDLE_CONFIG,
    DISCORD_IMAGE_LIMIT,
    FIELD_LIMIT,
    IMAGE_PATH_LIMIT,
    STATUS_DISPLAY_OPTIONS,
)
from ..utils import clean_value
from .presence_config import as_bool

log = logging.getLogger("airplay-presence")

_IDLE_TEMPLATE = """\
# AirPlayPresence — custom Discord presence
#
# Shown while nothing is playing (stopped/idle), while playback is paused, and
# while a track is staged waiting for the cover-art tunnel.
# Save this file and the change is picked up automatically; the TUI (I) and
# the local web UI edit these same settings.
#
# Every line is free text and Discord requires 2-128 characters; leave a line
# empty to omit it entirely.

# Show the custom presence instead of clearing Discord (true/false)
enabled = {enabled}

# Discord activity type: listening | playing | watching | competing
activity_type = {activity_type}

# Line 1 (rendered as "Listening to ..." / "Playing ...")
name = {name}

# Line 2
details = {details}

# Line 3
state = {state}

# Line 4 (hover text for the image; only sent together with an image)
large_text = {large_text}

# Image: a public https:// URL, a Discord Developer Portal asset key, or a
# local image path (png/jpg/gif/webp). Local files are served to Discord
# through the cover-art tunnel, so they only appear once the tunnel is ready.
# Discord takes at most 256 characters for a URL or asset key.
image = {image}

# Member-list badge line: name | details | state
status_display = {status_display}

# Show an elapsed timer since the custom presence appeared (true/false)
show_timer = {show_timer}
"""

_IDLE_KEYS = (
    "enabled", "activity_type", "name", "details", "state", "large_text",
    "image", "status_display", "show_timer",
)
_TEXT_KEYS = ("name", "details", "state", "large_text", "image")


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _checked_image(value: str) -> str:
    """The image as configured, or ValueError: a cut URL or path points nowhere."""
    kind, _path = idle_image_target(value)
    label, limit = {
        "url": ("image URL", DISCORD_IMAGE_LIMIT),
        "local": ("image path", IMAGE_PATH_LIMIT),
    }.get(kind, ("image asset key", DISCORD_IMAGE_LIMIT))
    if len(value) > limit:
        raise ValueError(f"{label} is {len(value)} characters long, the limit is {limit}")
    return value


def normalize_idle_config(data) -> dict:
    """Validate a custom-presence mapping (file, TUI form, or web payload)."""
    mapping = dict(DEFAULT_IDLE_CONFIG)
    if not isinstance(data, dict):
        return mapping
    mapping["enabled"] = as_bool(data.get("enabled"), mapping["enabled"])
    activity = str(data.get("activity_type") or "").strip().lower()
    if activity in ACTIVITY_TYPE_OPTIONS:
        mapping["activity_type"] = activity
    for key in _TEXT_KEYS:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"invalid {key}")
        value = clean_value(value)
        mapping[key] = _checked_image(value) if key == "image" else value[:FIELD_LIMIT]
    display = str(data.get("status_display") or "").strip().lower()
    if display in STATUS_DISPLAY_OPTIONS:
        mapping["status_display"] = display
    mapping["show_timer"] = as_bool(data.get("show_timer"), mapping["show_timer"])
    return mapping


def render_idle_config(mapping: dict) -> str:
    values = {key: mapping.get(key, DEFAULT_IDLE_CONFIG[key]) for key in _IDLE_KEYS}
    for key in ("enabled", "show_timer"):
        values[key] = "true" if values[key] else "false"
    return _IDLE_TEMPLATE.format(**values)


def parse_idle_config(text: str) -> dict:
    data: dict = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        if not sep:
            continue
        data[key.strip().lower()] = _unquote(value.strip())
    return normalize_idle_config(data)


class IdlePresenceConfig:
    """The easy-to-edit custom-presence file, reloaded when it changes on disk."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mapping: dict = dict(DEFAULT_IDLE_CONFIG)
        self._revision = 1
        self._stamp: tuple[int, int] | None = None
        self._load(create=True)

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def _stamp_of(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load(self, create: bool = False) -> bool:
        stamp = self._stamp_of()
        if stamp is None:
            if create:
                self._write(self._mapping)
            return False
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        try:
            mapping = parse_idle_config(text)
        except ValueError as exc:
            log.warning(
                "invalid custom presence file %s (%s), keeping previous values", self.path, exc
            )
            self._stamp = stamp
            return False
        with self._lock:
            changed = mapping != self._mapping
            self._mapping = mapping
            if changed:
                self._revision += 1
        self._stamp = stamp
        return changed

    def _write(self, mapping: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(render_idle_config(mapping), encoding="utf-8")
            os.replace(tmp, self.path)
            self._stamp = self._stamp_of()
        except OSError as exc:
            log.warning("cannot save custom presence to %s: %s", self.path, exc)

    def get(self) -> dict:
        with self._lock:
            return dict(self._mapping)

    def set(self, mapping) -> dict:
        data = normalize_idle_config(mapping)
        with self._lock:
            self._mapping = data
            self._revision += 1
        self._write(data)
        log.info("custom presence saved to %s", self.path)
        return self.get()

    def reload_if_changed(self) -> bool:
        stamp = self._stamp_of()
        if stamp is None or stamp == self._stamp:
            return False
        changed = self._load()
        if changed:
            log.info("custom presence file changed: %s", self.path)
        return changed
