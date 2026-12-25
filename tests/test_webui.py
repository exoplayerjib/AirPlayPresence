from __future__ import annotations

import json
import urllib.request

from airplay_presence.artwork import InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.playback import ProgressTracker, SessionStore
from airplay_presence.ui.webui import make_ui_server
from tests.fakes import FakeTunnel, make_jpeg


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def _post_json(url: str, payload: dict):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def test_webui_routes_art_and_config_preserves_buttons(tmp_path):
    progress = ProgressTracker()
    progress.set(12.0, 120.0)
    state = SessionStore(progress)
    state.set_now_playing({"title": "Neon", "artist": "Artist", "album": "Album"}, None)

    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    tunnel = FakeTunnel(url="https://demo.trycloudflare.com")
    local_art = InMemoryLocalArtSource(tunnel)
    jpeg = make_jpeg()
    local_art.update_bytes(jpeg)

    events = []
    server = make_ui_server(
        0,
        state,
        tmp_path / "unused.jpg",
        config,
        lambda: events.append("config"),
        idle_config=idle_config,
        on_idle_change=lambda: events.append("idle"),
        on_buttons_change=lambda: events.append("buttons"),
        tunnel=tunnel,
        local_art=local_art,
    )
    assert server is not None
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        code, ctype, html = _get(f"{base}/")
        assert code == 200 and "text/html" in ctype and b"Now Playing" in html

        code, _, raw_state = _get(f"{base}/state")
        assert code == 200
        st = json.loads(raw_state)
        assert st["title"] == "Neon"
        assert st["art"] == local_art.art_stamp()
        rev_before = st["config_rev"]
        idle_rev_before = st["idle_rev"]

        code, ctype, art = _get(f"{base}/art?t=123")
        assert code == 200 and ctype == "image/jpeg" and art == jpeg

        # Save buttons via POST /buttons
        code, saved_btns = _post_json(f"{base}/buttons", {
            "buttons_enabled": True,
            "buttons_on_music": True,
            "buttons_on_idle": False,
            "buttons": [{"enabled": True, "label": "Link", "url": "https://example.com"}],
        })
        assert code == 200 and saved_btns["enabled"] is True
        assert "buttons" in events

        # Later POST /config MUST NOT wipe stored buttons
        code, saved_cfg = _post_json(f"{base}/config", {
            "name": "apple music",
            "details": "title",
            "state": "artist",
            "large_text": "album",
            "status_display": "state",
        })
        assert code == 200
        assert saved_cfg["buttons_enabled"] is True
        assert saved_cfg["buttons"][0]["label"] == "Link"
        assert "config" in events

        # /state exposes bumped config_rev and idle_rev for live TUI <-> Web UI sync
        idle_config.set({"enabled": True, "name": "Away"})
        code, _, raw_state2 = _get(f"{base}/state")
        assert code == 200
        st2 = json.loads(raw_state2)
        assert st2["config_rev"] > rev_before
        assert st2["idle_rev"] > idle_rev_before

        # GET /idle-config works
        code, _, raw_idle = _get(f"{base}/idle-config")
        assert code == 200 and "config" in json.loads(raw_idle)
    finally:
        server.shutdown()
        server.server_close()
