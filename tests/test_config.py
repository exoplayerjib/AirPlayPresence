from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path

import pytest

from airplay_presence.artwork import idle_image_target, read_idle_image
from airplay_presence.config import (
    IdlePresenceConfig,
    PresenceConfig,
    normalize_buttons_config,
    parse_idle_config,
    render_idle_config,
    valid_source,
)
from airplay_presence.constants import (
    DEFAULT_CONFIG,
    DEFAULT_IDLE_CONFIG,
    DISCORD_IMAGE_LIMIT,
    FIELD_LIMIT,
    IMAGE_PATH_LIMIT,
    ROTATION_MAX_INTERVAL,
    ROTATION_MIN_INTERVAL,
)


def test_valid_source():
    assert valid_source("title")
    assert valid_source("apple music")
    assert valid_source("none")
    assert valid_source("custom:Hello")
    assert not valid_source("custom:")
    assert not valid_source("custom:   ")
    assert not valid_source("unknown")


def test_presence_config_merge_on_save_and_clamping(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        **DEFAULT_CONFIG,
        "status_rotation_interval": 9999,
        "status_rotation_order": ["state", "state", "name", "bogus"],
    }))
    cfg = PresenceConfig(cfg_path)
    rev0 = cfg.revision
    assert cfg.get()["status_rotation_interval"] == ROTATION_MAX_INTERVAL
    assert cfg.get()["status_rotation_order"] == ["state", "name"]

    cfg.set_buttons({
        "buttons_enabled": True,
        "buttons_on_music": True,
        "buttons_on_idle": False,
        "buttons": [{"enabled": True, "label": "Open", "url": "https://example.com"}],
    })
    assert cfg.get()["buttons_enabled"] is True
    assert cfg.revision == rev0 + 1

    # Updating slots must NOT wipe stored buttons
    cfg.set({"details": "album", "status_rotation_interval": 1})
    assert cfg.revision == rev0 + 2
    saved = cfg.get()
    assert saved["details"] == "album"
    assert saved["buttons_enabled"] is True
    assert saved["buttons"][0]["label"] == "Open"
    assert saved["status_rotation_interval"] == 1

    # Reload clamps low interval
    reloaded = PresenceConfig(cfg_path)
    assert reloaded.get()["status_rotation_interval"] == ROTATION_MIN_INTERVAL


def test_normalize_buttons_config_rejects_bad_types():
    with pytest.raises(ValueError):
        normalize_buttons_config({"buttons": "not-a-list"})
    with pytest.raises(ValueError):
        normalize_buttons_config({"buttons": [{"label": 123}]})
    with pytest.raises(ValueError):
        normalize_buttons_config({"buttons": [{"url": 456}]})


def test_idle_config_roundtrip_and_reload(tmp_path):
    idle_path = tmp_path / "idle-presence.conf"
    idle = IdlePresenceConfig(idle_path)
    rev0 = idle.revision
    assert idle_path.exists()
    assert idle.get() == DEFAULT_IDLE_CONFIG

    updated = idle.set({
        "enabled": True,
        "activity_type": "playing",
        "name": "Chilling",
        "details": "Idle",
        "state": "Ready",
        "show_timer": True,
    })
    assert updated["enabled"] is True
    assert updated["activity_type"] == "playing"
    assert idle.revision == rev0 + 1

    parsed = parse_idle_config(render_idle_config(updated))
    assert parsed == updated

    # Unquoting works
    parsed_q = parse_idle_config('enabled = "yes"\nname = \'Quoted\'\n')
    assert parsed_q["enabled"] is True
    assert parsed_q["name"] == "Quoted"

    # External disk edit triggers reload_if_changed
    new_text = render_idle_config({**updated, "details": "Away"})
    idle_path.write_text(new_text, encoding="utf-8")
    stat = idle_path.stat()
    os.utime(idle_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert idle.reload_if_changed() is True
    assert idle.get()["details"] == "Away"
    assert idle.revision == rev0 + 2


def _long(prefix: str, length: int) -> str:
    return prefix + "x" * (length - len(prefix))


def _hand_edit(path: Path, image: str, **extra) -> None:
    before = path.stat().st_mtime_ns
    path.write_text(render_idle_config({**DEFAULT_IDLE_CONFIG, "image": image, **extra}))
    os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


@pytest.mark.parametrize("image", [
    _long("https://cdn.example/a.png?ex=1&sig=", 202),
    _long("https://cdn.example/a.png?ex=1&sig=", DISCORD_IMAGE_LIMIT),
    _long("asset_", DISCORD_IMAGE_LIMIT),
    _long("/home/user/pictures/", 200) + "/" + "y" * 200 + ".png",
    ("/" + "d" * 99) * 40 + "/" + "z" * (IMAGE_PATH_LIMIT - 4005) + ".png",
], ids=["signed-url", "url-at-limit", "asset-at-limit", "path", "path-at-limit"])
def test_idle_image_survives_save_and_reload(tmp_path, image):
    path = tmp_path / "idle-presence.conf"
    idle = IdlePresenceConfig(path)
    assert idle.set({"enabled": True, "image": image})["image"] == image
    assert IdlePresenceConfig(path).get()["image"] == image


@pytest.mark.parametrize("image, limit", [
    (_long("https://cdn.example/a.png?sig=", DISCORD_IMAGE_LIMIT + 1), DISCORD_IMAGE_LIMIT),
    (_long("asset_", DISCORD_IMAGE_LIMIT + 1), DISCORD_IMAGE_LIMIT),
    (_long("/pictures/", IMAGE_PATH_LIMIT + 1), IMAGE_PATH_LIMIT),
    (_long("~/pictures/", IMAGE_PATH_LIMIT + 1), IMAGE_PATH_LIMIT),
], ids=["url", "asset", "path", "home-path"])
def test_overlong_idle_image_is_rejected_and_not_saved(tmp_path, image, limit):
    path = tmp_path / "idle-presence.conf"
    idle = IdlePresenceConfig(path)
    idle.set({"enabled": True, "image": "https://cdn.example/ok.png"})
    stored, content, revision = idle.get(), path.read_bytes(), idle.revision

    with pytest.raises(ValueError, match=rf"image.*{len(image)}.*{limit}"):
        idle.set({"enabled": True, "image": image})
    assert idle.get() == stored
    assert idle.revision == revision
    assert path.read_bytes() == content


def test_text_lines_are_still_cut_to_the_field_limit():
    saved = parse_idle_config(f"name = {'n' * 200}\nlarge_text = {'t' * 200}\n")
    assert len(saved["name"]) == len(saved["large_text"]) == FIELD_LIMIT


def test_odd_idle_images_can_always_be_classified(monkeypatch):
    # The coordinator, the TUI and the web UI classify the stored value unguarded
    unknown_home = "~no-such-user-here/idle.png"
    assert parse_idle_config(f"image = {unknown_home}\n")["image"] == unknown_home
    assert idle_image_target(unknown_home)[0] == "local"
    assert read_idle_image(unknown_home) is None

    def too_long(self, **_kwargs):
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    # Path.exists() raises for names over 255 bytes before Python 3.14
    monkeypatch.setattr(Path, "exists", too_long)
    asset = _long("asset_", DISCORD_IMAGE_LIMIT)
    assert parse_idle_config(f"image = {asset}\n")["image"] == asset
    assert idle_image_target(asset) == ("asset", None)


def test_invalid_hand_edit_is_reported_once_and_left_alone(tmp_path, caplog):
    path = tmp_path / "idle-presence.conf"
    idle = IdlePresenceConfig(path)
    idle.set({"enabled": True, "name": "Away", "image": "my_asset"})
    good, revision = idle.get(), idle.revision

    _hand_edit(path, _long("https://cdn.example/", 300), name="Broken")
    content = path.read_bytes()
    with caplog.at_level(logging.WARNING, logger="airplay-presence"):
        assert [idle.reload_if_changed() for _ in range(5)] == [False] * 5
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert str(path) in warnings[0] and "300" in warnings[0] and str(DISCORD_IMAGE_LIMIT) in warnings[0]
    assert idle.get() == good and idle.revision == revision
    assert path.read_bytes() == content

    # Starting up on the same file neither rewrites it nor fails
    assert IdlePresenceConfig(path).get() == DEFAULT_IDLE_CONFIG
    assert path.read_bytes() == content

    # Fixing the file picks it up again
    _hand_edit(path, "https://cdn.example/fixed.png", name="Fixed")
    assert idle.reload_if_changed() is True
    assert idle.get()["name"] == "Fixed"
    assert idle.get()["image"] == "https://cdn.example/fixed.png"
