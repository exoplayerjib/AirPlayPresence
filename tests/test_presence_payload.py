from __future__ import annotations

from pypresence import ActivityType, StatusDisplayType

from airplay_presence.constants import DEFAULT_CONFIG
from airplay_presence.presence.payload import (
    build_idle_payload,
    build_payload,
    resolve_button,
    resolve_buttons,
    slot_value,
)


def test_slot_value_rules():
    meta = {"title": "A", "artist": "X" * 200, "album": "OK"}
    assert slot_value("title", meta) is None  # < 2 chars dropped
    assert len(slot_value("artist", meta) or "") == 128  # clipped to 128
    assert slot_value("apple music", meta) == "Apple Music"
    assert slot_value("custom:My Radio", meta) == "My Radio"
    assert slot_value("none", meta) is None


def test_build_payload_omits_large_text_without_image_and_sets_timers():
    meta = {"title": "Song Name", "artist": "The Band", "album": "Great Album"}
    payload = build_payload(meta, None, (30.0, 180.0), DEFAULT_CONFIG, now=1000.0)
    assert payload["activity_type"] == ActivityType.LISTENING
    assert "large_image" not in payload
    assert "large_text" not in payload
    assert payload["start"] == 970
    assert payload["end"] == 1150
    assert payload["status_display_type"] == StatusDisplayType.STATE

    with_art = build_payload(meta, "https://example.com/art.jpg", None, DEFAULT_CONFIG)
    assert with_art["large_image"] == "https://example.com/art.jpg"
    assert with_art["large_text"] == "Great Album"
    assert "start" not in with_art


def test_buttons_token_expansion_and_idle_filtering():
    meta = {"title": "My Song", "artist": "Cool Artist"}
    slot = {
        "enabled": True,
        "label": "Search {title} {unknown}",
        "url": "https://example.com/?q={artist}+{title}",
    }
    btn, reason = resolve_button(slot, meta, for_idle=False)
    assert reason == "ok"
    assert btn == {
        "label": "Search My Song {unknown}",
        "url": "https://example.com/?q=Cool+Artist+My+Song",
    }

    # Track-token button must be omitted from idle presence
    idle_btn, idle_reason = resolve_button(slot, None, for_idle=True)
    assert idle_btn is None
    assert idle_reason == "needs a track"

    # Invalid URL rejected
    bad_btn, bad_reason = resolve_button(
        {"enabled": True, "label": "Click", "url": "ftp://example.com"}, meta
    )
    assert bad_btn is None
    assert bad_reason == "URL must be http(s)"

    # Static button included on idle when enabled
    cfg = {
        **DEFAULT_CONFIG,
        "buttons_enabled": True,
        "buttons_on_music": True,
        "buttons_on_idle": True,
        "buttons": [
            slot,
            {"enabled": True, "label": "Home", "url": "https://example.com"},
        ],
    }
    assert len(resolve_buttons(cfg, meta, for_idle=False)) == 2
    assert resolve_buttons(cfg, None, for_idle=True) == [
        {"label": "Home", "url": "https://example.com"}
    ]


def test_build_idle_payload_activity_types_and_timer():
    idle = {
        "enabled": True,
        "activity_type": "watching",
        "name": "Streams",
        "details": "Waiting",
        "state": "",
        "large_text": "Hover",
        "status_display": "state",  # missing -> falls back to name
        "show_timer": True,
    }
    payload = build_idle_payload(idle, None, idle_since=500.0)
    assert payload["activity_type"] == ActivityType.WATCHING
    assert payload["status_display_type"] == StatusDisplayType.NAME
    assert payload["start"] == 500
    assert "large_text" not in payload
