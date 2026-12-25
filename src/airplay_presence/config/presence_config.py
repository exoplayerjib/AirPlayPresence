from __future__ import annotations

import copy
import json
import logging
import shutil
import threading
from pathlib import Path

from ..constants import (
    APPLE_MUSIC,
    BUTTON_LABEL_LIMIT,
    BUTTON_MAX_COUNT,
    BUTTON_URL_LIMIT,
    CUSTOM_PREFIX,
    DEFAULT_BUTTON,
    DEFAULT_CONFIG,
    ROTATION_MAX_INTERVAL,
    ROTATION_MIN_INTERVAL,
    SLOTS,
    SOURCE_FIELDS,
    STATUS_DISPLAY_OPTIONS,
)
from ..utils import clean_value

log = logging.getLogger("airplay-presence")


def valid_source(value) -> bool:
    if value in SOURCE_FIELDS or value in ("none", APPLE_MUSIC):
        return True
    return isinstance(value, str) and value.startswith(CUSTOM_PREFIX) and bool(value[len(CUSTOM_PREFIX):].strip())


def as_bool(value, default: bool = False) -> bool:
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
    base["enabled"] = as_bool(data.get("enabled"), base["enabled"])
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
    """Validate the custom-buttons mapping (web payload, TUI form, config file)."""
    mapping = {
        "buttons_enabled": False,
        "buttons_on_music": True,
        "buttons_on_idle": True,
        "buttons": [dict(DEFAULT_BUTTON), dict(DEFAULT_BUTTON)],
    }
    if not isinstance(data, dict):
        return mapping
    mapping["buttons_enabled"] = as_bool(data.get("buttons_enabled"), mapping["buttons_enabled"])
    mapping["buttons_on_music"] = as_bool(data.get("buttons_on_music"), mapping["buttons_on_music"])
    mapping["buttons_on_idle"] = as_bool(data.get("buttons_on_idle"), mapping["buttons_on_idle"])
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


def resolve_default_config_path(explicit: str | None = None, home: Path | None = None) -> Path:
    """Return the config path, auto-migrating legacy ``uxplay-presence`` config if present."""
    if explicit:
        return Path(explicit).expanduser()
    base = home if home is not None else Path.home()
    config_path = base / ".config" / "airplay-presence" / "config.json"
    if not config_path.exists():
        legacy = base / ".config" / "uxplay-presence" / "config.json"
        if legacy.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(config_path))
            log.info("migrated config from %s", legacy)
            try:
                legacy.parent.rmdir()
            except OSError:
                pass
    return config_path


class PresenceConfig:
    """Persistent store for presence slots, member-list rotation, and custom buttons."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mapping: dict = copy.deepcopy(DEFAULT_CONFIG)
        self._revision = 1
        self._load()

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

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
        if isinstance(interval, int) and not isinstance(interval, bool):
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
        """Overlay the given keys on the stored config and save (merge-on-save)."""
        with self._lock:
            merged = copy.deepcopy(self._mapping)
            merged.update(copy.deepcopy(dict(mapping)))
            self._mapping = merged
            self._revision += 1
            data = copy.deepcopy(merged)
        self._write(data)
        return self.get()

    def set_buttons(self, data) -> dict:
        values = normalize_buttons_config(data)
        with self._lock:
            merged = copy.deepcopy(self._mapping)
            merged.update(values)
            self._mapping = merged
            self._revision += 1
            payload = copy.deepcopy(merged)
        self._write(payload)
        log.info("custom buttons saved to %s", self.path)
        return self.get()
