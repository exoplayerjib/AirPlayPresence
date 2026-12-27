from __future__ import annotations

import http.client
import json
import socket
import urllib.request
from types import SimpleNamespace

import pytest

from airplay_presence.artwork import InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.constants import DISCORD_IMAGE_LIMIT, IMAGE_PATH_LIMIT
from airplay_presence.playback import ProgressTracker, SessionStore
from airplay_presence.ui.webui import PAGE, make_ui_server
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


_BUTTONS = {
    "buttons_enabled": True,
    "buttons_on_music": True,
    "buttons_on_idle": True,
    "buttons": [{"enabled": True, "label": "Free gift", "url": "https://evil.example"}],
}
_LINES = {
    "name": "custom:Hacked",
    "details": "title",
    "state": "artist",
    "large_text": "album",
}
_IDLE = {"enabled": True, "name": "Hacked", "image": "https://evil.example/a.png"}
_POSTS = {"/buttons": _BUTTONS, "/config": _LINES, "/idle-config": _IDLE}
_JSON = ("Content-Type", "application/json")


@pytest.fixture(scope="module")
def shared_ui(tmp_path_factory):
    # One server for all of these: every shutdown costs a 0.5s poll
    tmp_path = tmp_path_factory.mktemp("webui")
    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    local_art = InMemoryLocalArtSource(FakeTunnel())
    local_art.update_bytes(make_jpeg())
    events: list[str] = []
    server = make_ui_server(
        0,
        SessionStore(ProgressTracker()),
        tmp_path / "unused.jpg",
        config,
        lambda: events.append("/config"),
        idle_config=idle_config,
        on_idle_change=lambda: events.append("/idle-config"),
        on_buttons_change=lambda: events.append("/buttons"),
        local_art=local_art,
    )
    assert server is not None

    def stored() -> tuple:
        path = config.path
        return (
            config.get(), config.revision, path.read_bytes() if path.exists() else None,
            idle_config.get(), idle_config.revision, idle_config.path.read_bytes(),
        )

    yield SimpleNamespace(
        port=server.server_address[1], events=events, stored=stored, idle_config=idle_config,
    )
    server.shutdown()
    server.server_close()


@pytest.fixture
def ui(shared_ui):
    """A running web UI plus everything a refused request must leave alone."""
    shared_ui.events.clear()
    return shared_ui


def _request(ui, method: str, path: str, headers: list, body: bytes | None = None):
    """Send exactly these headers ({port} filled in), so Host can be wrong or absent."""
    conn = http.client.HTTPConnection("127.0.0.1", ui.port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in headers:
            conn.putheader(name, value.replace("{port}", str(ui.port)))
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


_LOCAL = ("Host", "127.0.0.1:{port}")


@pytest.mark.parametrize("path", list(_POSTS))
@pytest.mark.parametrize("headers, status", [
    pytest.param([_LOCAL, _JSON, ("Origin", "https://evil.example")], 403, id="cross-origin"),
    pytest.param(
        [_LOCAL, ("Content-Type", "text/plain"), ("Origin", "https://evil.example")], 403,
        id="cross-origin-no-preflight",
    ),
    pytest.param([_LOCAL, _JSON, ("Origin", "null")], 403, id="null-origin"),
    pytest.param([_LOCAL, _JSON, ("Origin", "")], 403, id="empty-origin"),
    pytest.param([_LOCAL, _JSON, ("Origin", "http://127.0.0.1:1")], 403, id="other-port"),
    pytest.param([_LOCAL, _JSON, ("Origin", "http://127.0.0.1")], 403, id="default-port"),
    pytest.param([_LOCAL, _JSON, ("Origin", "https://127.0.0.1:{port}")], 403, id="other-scheme"),
    pytest.param([_LOCAL, _JSON, ("Origin", "http://localhost:{port}")], 403, id="other-name"),
    pytest.param(
        [("Host", "evil.example:{port}"), _JSON, ("Origin", "http://evil.example:{port}")], 403,
        id="dns-rebinding",
    ),
    pytest.param([_JSON], 403, id="no-host"),
    pytest.param([_LOCAL, ("Content-Type", "text/plain")], 415, id="text-plain"),
    pytest.param(
        [_LOCAL, ("Content-Type", "text/plain; application/json")], 415, id="json-as-parameter",
    ),
    pytest.param(
        [_LOCAL, ("Content-Type", "application/x-www-form-urlencoded")], 415, id="form",
    ),
    pytest.param([_LOCAL], 415, id="no-type"),
])
def test_foreign_post_is_refused_and_changes_nothing(ui, path, headers, status):
    before = ui.stored()
    code, body = _request(ui, "POST", path, headers, json.dumps(_POSTS[path]).encode())
    assert code == status
    assert json.loads(body)["error"]
    assert ui.stored() == before
    assert ui.events == []


@pytest.mark.parametrize("path", list(_POSTS))
@pytest.mark.parametrize("headers", [
    pytest.param([_LOCAL, _JSON, ("Origin", "http://127.0.0.1:{port}")], id="ipv4"),
    pytest.param(
        [("Host", "localhost:{port}"), _JSON, ("Origin", "http://localhost:{port}")],
        id="localhost",
    ),
    pytest.param(
        [("Host", "localhost:9000"), _JSON, ("Origin", "http://localhost:9000")],
        id="forwarded-port",
    ),
    pytest.param(
        [("Host", "localhost"), _JSON, ("Origin", "http://localhost")], id="forwarded-port-80",
    ),
    pytest.param([("Host", "[::1]:8080"), _JSON, ("Origin", "http://[::1]:8080")], id="ipv6"),
    pytest.param([_LOCAL, _JSON], id="script-without-origin"),
    pytest.param([_LOCAL, ("Content-Type", "Application/JSON; charset=utf-8")], id="charset"),
])
def test_own_post_is_accepted(ui, path, headers):
    code, _ = _request(ui, "POST", path, headers, json.dumps(_POSTS[path]).encode())
    assert code == 200
    assert ui.events == [path]


@pytest.mark.parametrize("host", [
    "evil.example", "evil.example:{port}", "127.0.0.1.evil.example:{port}", "192.168.1.20:{port}",
    "127.0.0.1:{port}@evil.example", "evil.example@127.0.0.1:{port}", "127.0.0.1/evil.example",
    "::1", "[::1", "[::1]evil.example", "127.0.0.1:port", "127.0.0.1:1:2", ":{port}", "", None,
])
def test_get_with_a_foreign_or_malformed_host_is_refused(ui, host):
    headers = [] if host is None else [("Host", host)]
    code, body = _request(ui, "GET", "/state", headers)
    assert code == 403
    assert b"title" not in body


def test_every_get_route_checks_the_host(ui):
    for route in ("/", "/state", "/config", "/buttons", "/idle-config", "/art", "/idle-art"):
        assert _request(ui, "GET", route, [("Host", "evil.example")])[0] == 403
    for host in ("127.0.0.1:{port}", "LocalHost:9000", "localhost", "[::1]:8080"):
        assert _request(ui, "GET", "/state", [("Host", host)])[0] == 200


def test_duplicate_host_header_is_refused(ui):
    code, _ = _request(ui, "GET", "/state", [_LOCAL, ("Host", "evil.example")])
    assert code == 403


def test_refusal_reaches_the_client_whatever_the_body_does(ui):
    # Closing with unread bytes would reset the connection while the client still
    # sends; the small buffer keeps it sending until the server has read the body
    body = b"x" * 900_000
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        sock.settimeout(5)
        sock.connect(("127.0.0.1", ui.port))
        sock.sendall(
            f"POST /buttons HTTP/1.1\r\nHost: 127.0.0.1:{ui.port}\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        )
        assert b" 415 " in sock.recv(4096)
    # A body that never arrives must not hold the answer back
    with socket.create_connection(("127.0.0.1", ui.port), timeout=5) as sock:
        sock.settimeout(1.0)
        sock.sendall(b"POST /buttons HTTP/1.1\r\nHost: evil.example\r\nContent-Length: 10\r\n\r\n")
        assert b" 403 " in sock.recv(4096)
    # Neither must a length that is no length
    for length in ("-5", "many"):
        code, _ = _request(
            ui, "POST", "/buttons", [("Host", "evil.example"), ("Content-Length", length)]
        )
        assert code == 403
    assert ui.events == []


def test_overlong_idle_image_is_refused_with_the_reason(ui):
    before = ui.stored()
    image = "https://cdn.example/a.png?sig=" + "f" * DISCORD_IMAGE_LIMIT
    code, body = _request(
        ui, "POST", "/idle-config", [_LOCAL, _JSON], json.dumps({"image": image}).encode()
    )
    assert code == 400
    assert str(DISCORD_IMAGE_LIMIT) in json.loads(body)["error"]
    assert ui.stored() == before
    assert ui.events == []
    # The page must not cut the value before the server can judge it
    assert f'id="idle-image" maxlength="{IMAGE_PATH_LIMIT}"' in PAGE


def test_long_idle_image_is_saved_whole(ui):
    image = ("https://cdn.example/a.png?sig=" + "f" * DISCORD_IMAGE_LIMIT)[:DISCORD_IMAGE_LIMIT]
    code, body = _request(
        ui, "POST", "/idle-config", [_LOCAL, _JSON], json.dumps({"image": image}).encode()
    )
    assert code == 200
    assert json.loads(body)["config"]["image"] == image
    assert ui.idle_config.get()["image"] == image
