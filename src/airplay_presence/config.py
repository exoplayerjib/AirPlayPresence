from __future__ import annotations

import copy
import logging
import json
import os
import threading
from pathlib import Path

from .constants import (
    ACTIVITY_TYPE_OPTIONS, APPLE_MUSIC, BUTTON_LABEL_LIMIT, BUTTON_MAX_COUNT,
    BUTTON_URL_LIMIT, CUSTOM_PREFIX, DEFAULT_BUTTON, DEFAULT_CONFIG,
    DEFAULT_IDLE_CONFIG, FIELD_LIMIT, ROTATION_MAX_INTERVAL,
    ROTATION_MIN_INTERVAL, SOURCE_FIELDS, STATUS_DISPLAY_OPTIONS, SLOTS,
)
from .utils import clean_value


log = logging.getLogger("airplay-presence")

def valid_source(value) -> bool:
    if value in SOURCE_FIELDS or value in ("none", APPLE_MUSIC):
        return True
    return isinstance(value, str) and value.startswith(CUSTOM_PREFIX) and bool(value[len(CUSTOM_PREFIX):].strip())


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def normalize_button_slot(data, default: dict | None = None) -> dict:
    """Validate one Discord presence button (enabled/label/url)."""
    base = dict(default or DEFAULT_BUTTON)
    if not isinstance(data, dict):
        return base
    base["enabled"] = _as_bool(data.get("enabled"), base["enabled"])
    label = data.get("label")
    if label is None:
        pass
    elif isinstance(label, str):
        base["label"] = clean_value(label)[:BUTTON_LABEL_LIMIT]
    else:
        raise ValueError("invalid button label")
    url = data.get("url")
    if url is None:
        pass
    elif isinstance(url, str):
        base["url"] = url.strip()[:BUTTON_URL_LIMIT]
    else:
        raise ValueError("invalid button url")
    return base


def normalize_buttons_config(data) -> dict:
    """Validate the custom-buttons mapping (web payload, TUI form, config file).

    Always returns all three toggles plus exactly BUTTON_MAX_COUNT slots.
    Raises ValueError only when a provided value has the wrong type.
    """
    mapping = {
        "buttons_enabled": False,
        "buttons_on_music": True,
        "buttons_on_idle": True,
        "buttons": [dict(DEFAULT_BUTTON), dict(DEFAULT_BUTTON)],
    }
    if not isinstance(data, dict):
        return mapping
    mapping["buttons_enabled"] = _as_bool(data.get("buttons_enabled"), mapping["buttons_enabled"])
    mapping["buttons_on_music"] = _as_bool(data.get("buttons_on_music"), mapping["buttons_on_music"])
    mapping["buttons_on_idle"] = _as_bool(data.get("buttons_on_idle"), mapping["buttons_on_idle"])
    slots = data.get("buttons")
    if slots is None:
        return mapping
    if not isinstance(slots, list):
        raise ValueError("invalid buttons")
    normalized = []
    for index in range(BUTTON_MAX_COUNT):
        slot = slots[index] if index < len(slots) else DEFAULT_BUTTON
        try:
            normalized.append(normalize_button_slot(slot))
        except ValueError:
            raise ValueError(f"invalid button {index + 1}") from None
    mapping["buttons"] = normalized
    return mapping


class PresenceConfig:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._mapping: dict = copy.deepcopy(DEFAULT_CONFIG)
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if "large_text" not in data:
            log.info("config %s predates the fourth presence line, applying new defaults", self.path)
            return
        mapping = copy.deepcopy(DEFAULT_CONFIG)
        for slot in SLOTS:
            value = data.get(slot)
            if valid_source(value):
                mapping[slot] = value
        display = data.get("status_display")
        if display in STATUS_DISPLAY_OPTIONS:
            mapping["status_display"] = display
        mapping["status_rotation"] = bool(data.get("status_rotation"))
        order = data.get("status_rotation_order")
        if isinstance(order, list):
            mapping["status_rotation_order"] = list(
                dict.fromkeys(v for v in order if v in STATUS_DISPLAY_OPTIONS)
            )
        interval = data.get("status_rotation_interval")
        if isinstance(interval, int):
            mapping["status_rotation_interval"] = max(
                ROTATION_MIN_INTERVAL, min(ROTATION_MAX_INTERVAL, interval)
            )
        try:
            buttons = normalize_buttons_config({
                key: data[key] for key in (
                    "buttons_enabled", "buttons_on_music", "buttons_on_idle", "buttons",
                ) if key in data
            })
        except ValueError:
            log.warning("invalid buttons in %s, keeping defaults", self.path)
        else:
            mapping.update(buttons)
        with self._lock:
            self._mapping = mapping

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._mapping)

    def _write(self, mapping: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            log.warning("cannot save config to %s: %s", self.path, exc)

    def set(self, mapping: dict) -> dict:
        """Overlay the given keys on the stored config and save.

        Keys that are absent keep their current values, so the presence-lines
        panel, the member-list rotation and the buttons panel can each save
        without clobbering the others.
        """
        with self._lock:
            merged = copy.deepcopy(self._mapping)
            merged.update(copy.deepcopy(dict(mapping)))
            self._mapping = merged
            data = copy.deepcopy(merged)
        self._write(data)
        return self.get()

    def set_buttons(self, data) -> dict:
        values = normalize_buttons_config(data)
        with self._lock:
            merged = copy.deepcopy(self._mapping)
            merged.update(values)
            self._mapping = merged
            data = copy.deepcopy(merged)
        self._write(data)
        log.info("custom buttons saved to %s", self.path)
        return self.get()


# ---------------------------------------------------------------- custom presence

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


def normalize_idle_config(data) -> dict:
    """Validate a custom-presence mapping (file, TUI form, or web payload).

    Unknown/missing values fall back to the defaults; text is stripped of
    formatting characters and capped at Discord's field limit. Raises
    ValueError only when a provided value has the wrong type.
    """
    mapping = dict(DEFAULT_IDLE_CONFIG)
    if not isinstance(data, dict):
        return mapping
    mapping["enabled"] = _as_bool(data.get("enabled"), mapping["enabled"])
    activity = str(data.get("activity_type") or "").strip().lower()
    if activity in ACTIVITY_TYPE_OPTIONS:
        mapping["activity_type"] = activity
    for key in _TEXT_KEYS:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"invalid {key}")
        mapping[key] = clean_value(value)[:FIELD_LIMIT]
    display = str(data.get("status_display") or "").strip().lower()
    if display in STATUS_DISPLAY_OPTIONS:
        mapping["status_display"] = display
    mapping["show_timer"] = _as_bool(data.get("show_timer"), mapping["show_timer"])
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

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._mapping: dict = dict(DEFAULT_IDLE_CONFIG)
        self._stamp: tuple[int, int] | None = None
        self._load(create=True)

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
        except ValueError:
            log.warning("invalid custom presence file %s, keeping previous values", self.path)
            self._stamp = stamp
            return False
        with self._lock:
            changed = mapping != self._mapping
            self._mapping = mapping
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
