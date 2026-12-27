from __future__ import annotations

import logging
import os
import socket
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from airplay_presence.artwork import ArtworkService, InMemoryLocalArtSource
from airplay_presence.cli import parse_args
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.core.bus import EventBus
from airplay_presence.core.events import ConfigUpdated
from airplay_presence.ipc import (
    ControlClient,
    ControlServer,
    DEFAULT_CONTROL_SOCKET,
    DaemonUnavailableError,
    RemoteUiSession,
)
from airplay_presence.playback import ProgressTracker, SessionStore
from airplay_presence.presence import PresenceService
from airplay_presence.ui.ringlog import RingBufferHandler
from airplay_presence.ui.tui import AirPlayPresenceApp, PresenceConfigScreen
from tests.fakes import FakeTunnel, make_jpeg


class _FakeAirPlayHandle:
    pid = 4242
    is_embedded = True

    def poll(self):
        return None


class _FakeAirPlay:
    def __init__(self) -> None:
        self.levels: tuple[list[float], list[float]] | None = None
        self.asked: list[int] = []

    def spectrum(self, bands: int):
        self.asked.append(bands)
        return self.levels

    def tui_handle(self):
        return (_FakeAirPlayHandle(), threading.Event())


class _FakeWebUI:
    def __init__(self) -> None:
        self.enabled = True
        self.running = False
        self.port = 8080
        self.url = "http://127.0.0.1:8080"
        self.last_error: str | None = None
        self.browser_allowed = False
        self.open_count = 0

    def launch(self) -> str | None:
        self.running = True
        return self.url

    def open_browser(self) -> bool:
        self.open_count += 1
        return True

    def stop(self) -> None:
        self.running = False


class _FakeMpris:
    is_connected = True


def _make_daemon(tmp_path: Path):
    bus = EventBus()
    events: list[ConfigUpdated] = []
    bus.subscribe(ConfigUpdated, events.append)

    tunnel = FakeTunnel(url="https://demo.trycloudflare.com")
    local_art = InMemoryLocalArtSource(tunnel)
    local_art.update_bytes(make_jpeg())
    artwork = ArtworkService(local_art)
    # Seed one cache entry so cache_entries RPC has data to return
    artwork.url_for({"title": "Pulse", "artist": "Synth", "album": "Wave"}, wait=False)

    progress = ProgressTracker()
    progress.set(42.0, 210.0)
    state = SessionStore(progress)
    state.set_now_playing({"title": "Pulse", "artist": "Synth", "album": "Wave"}, None)
    state.set_mode("music")
    state.set_status_line("state")
    state.set_payload({"name": "Apple Music", "details": "Pulse", "state": "Synth"})

    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    bridge = PresenceService("123", 5.0, dry_run=False, require_activation=True)
    webui = _FakeWebUI()
    stop_event = threading.Event()
    ring = RingBufferHandler(capacity=100, level=logging.INFO)
    ring.emit(logging.LogRecord("test", logging.INFO, __file__, 1, "daemon booted", (), None))
    ring.emit(logging.LogRecord("test", logging.WARNING, __file__, 2, "heads up", (), None))

    container = SimpleNamespace(
        args=SimpleNamespace(no_uxplay=False),
        bus=bus,
        config_path=config.path,
        image_path=tmp_path / "cover.jpg",
        state=state,
        bridge=bridge,
        tunnel=tunnel,
        mpris=_FakeMpris(),
        webui=webui,
        airplay=_FakeAirPlay(),
        local_art=local_art,
        artwork=artwork,
        config=config,
        idle_config=idle_config,
        stop_event=stop_event,
        activate_discord=lambda reason: bridge.activate(reason),
    )
    return container, ring, events


def _short_socket_path(tmp_path: Path) -> Path:
    # Keep AF_UNIX path short (<108 bytes on Linux)
    return tmp_path / "c.sock"


def test_cli_parse_attach_wait_and_daemon():
    attach_args = parse_args(["attach", "--socket", "/tmp/x.sock", "--wait", "7.5"])
    assert attach_args.command == "attach"
    assert attach_args.socket == "/tmp/x.sock"
    assert attach_args.wait == 7.5

    wait_args = parse_args(["wait", "--timeout", "3"])
    assert wait_args.command == "wait"
    assert wait_args.socket == DEFAULT_CONTROL_SOCKET
    assert wait_args.timeout == 3.0

    daemon_args = parse_args(["--daemon", "--dry-run", "--control-socket", "/tmp/d.sock"])
    assert daemon_args.command == "run"
    assert daemon_args.daemon is True
    assert daemon_args.dry_run is True
    assert daemon_args.control_socket == "/tmp/d.sock"


def test_control_server_permissions_stale_recovery_and_rpc_roundtrip(tmp_path):
    sock_path = _short_socket_path(tmp_path)
    # Create a stale regular file / dead socket first
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock_path))
    stale.close()

    container, ring, events = _make_daemon(tmp_path)
    server = ControlServer(sock_path, container, ring, dry_run=True, verbose=False)
    server.start()
    client = ControlClient(sock_path, timeout=2.0)
    try:
        mode = stat.S_IMODE(os.stat(sock_path).st_mode)
        assert mode == 0o600
        assert client.wait_ready(timeout=2.0) is True

        # Starting a second server on the same live socket must fail
        dup = ControlServer(sock_path, container, ring)
        with pytest.raises(RuntimeError, match="already in use"):
            dup.start()

        session = RemoteUiSession(client)
        session.connect()
        assert session.state.snapshot()["title"] == "Pulse"
        assert session.bridge.gate_required is True
        assert session.tunnel.ready is True
        assert session.mpris.is_connected is True
        assert session.airplay_handle.pid == 4242
        assert session.ring.trouble_total() == 1
        assert [ln.message for ln in session.ring.snapshot()] == ["daemon booted", "heads up"]

        # Incremental log syncing
        ring.emit(logging.LogRecord("test", logging.INFO, __file__, 3, "next line", (), None))
        session.poll()
        assert [ln.message for ln in session.ring.snapshot()] == [
            "daemon booted",
            "heads up",
            "next line",
        ]

        # Clear ring remotely
        session.ring.clear()
        assert session.ring.snapshot() == []
        assert ring.snapshot() == []

        # Cache entries fetched on demand
        entries = session.artwork.cache_entries()
        assert len(entries) == 1
        assert entries[0]["title"] == "Pulse"

        # Presence config update + event publication + ValueError propagation
        saved = session.config.set({"details": "album", "status_rotation": True})
        assert saved["details"] == "album"
        assert container.config.get()["details"] == "album"
        assert any(e.kind == "presence" for e in events)

        saved_btn = session.config.set_buttons({
            "buttons_enabled": True,
            "buttons_on_music": True,
            "buttons_on_idle": False,
            "buttons": [{"enabled": True, "label": "Open", "url": "https://example.com"}],
        })
        assert saved_btn["buttons_enabled"] is True
        assert any(e.kind == "buttons" for e in events)

        with pytest.raises(ValueError):
            session.config.set_buttons({"buttons": "not-a-list"})

        # Idle config update + external disk reload
        saved_idle = session.idle_config.set({"enabled": True, "details": "Away"})
        assert saved_idle["enabled"] is True
        assert container.idle_config.get()["details"] == "Away"
        assert any(e.kind == "idle" for e in events)
        assert session.idle_config.reload_if_changed() is False

        # Web UI remote controls
        assert session.webui.launch() == "http://127.0.0.1:8080"
        assert container.webui.running is True
        assert session.webui.open_browser() is True
        assert container.webui.open_count == 1
        session.webui.stop()
        assert container.webui.running is False

        # Discord gate activation
        assert session.activate_discord("approved via rpc") is True
        assert container.bridge.activated is True
    finally:
        client.close()
        server.shutdown()

    assert not sock_path.exists()
    with pytest.raises(DaemonUnavailableError):
        client.call("ping")


@pytest.mark.asyncio
async def test_remote_tui_detach_reattach_and_quit(tmp_path):
    sock_path = _short_socket_path(tmp_path)
    container, ring, _events = _make_daemon(tmp_path)
    server = ControlServer(sock_path, container, ring, dry_run=True, verbose=False)
    server.start()
    client1 = ControlClient(sock_path, timeout=2.0)
    client2 = ControlClient(sock_path, timeout=2.0)
    try:
        # First attach -> verify modal works -> detach with D (daemon stays alive)
        session1 = RemoteUiSession(client1)
        session1.connect()
        app1 = AirPlayPresenceApp(session1.build_ui_context())
        async with app1.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            assert app1.query_one("#btn-detach").display is True
            await pilot.press("p")
            await pilot.pause()
            assert isinstance(app1.screen, PresenceConfigScreen)
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
        assert app1.detached is True
        assert app1.quit_requested is False
        assert container.stop_event.is_set() is False

        # Emit another log while detached; second attach must see full history
        ring.emit(logging.LogRecord("test", logging.INFO, __file__, 10, "while detached", (), None))

        session2 = RemoteUiSession(client2)
        session2.connect()
        assert any(ln.message == "while detached" for ln in session2.ring.snapshot())
        app2 = AirPlayPresenceApp(session2.build_ui_context())
        async with app2.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
        assert app2.quit_requested is True
        assert app2.detached is False
        assert container.stop_event.is_set() is True
    finally:
        client1.close()
        client2.close()
        server.shutdown()


@pytest.mark.asyncio
async def test_remote_tui_exits_cleanly_when_daemon_stops(tmp_path):
    sock_path = _short_socket_path(tmp_path)
    container, ring, _events = _make_daemon(tmp_path)
    server = ControlServer(sock_path, container, ring, dry_run=True, verbose=False)
    server.start()
    client = ControlClient(sock_path, timeout=2.0)
    try:
        session = RemoteUiSession(client)
        session.connect()
        app = AirPlayPresenceApp(session.build_ui_context())
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            # Simulate `airplaypresence stop` in another terminal
            container.stop_event.set()
            session.poll()
            await pilot.pause(0.4)
        assert session.daemon_stopped is True
        assert app.quit_requested is False
        assert app.fatal_error is None
    finally:
        client.close()
        server.shutdown()


def test_remote_spectrum_streams_frames_and_stops_when_unwatched(tmp_path):
    sock_path = _short_socket_path(tmp_path)
    container, ring, _events = _make_daemon(tmp_path)
    container.airplay.levels = ([0.1234567, 0.5], [0.25, 0.75])
    server = ControlServer(sock_path, container, ring)
    server.start()
    client = ControlClient(sock_path, timeout=2.0)
    session = RemoteUiSession(client)

    def wait_for(predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    try:
        session.connect()
        feed = session.build_ui_context().spectrum
        assert feed is session.spectrum
        assert container.airplay.asked == []  # nothing is computed until someone watches

        assert wait_for(lambda: feed(2) == ([0.12346, 0.5], [0.25, 0.75]))
        assert set(container.airplay.asked) == {2}

        # Silence is passed through as None
        container.airplay.levels = None
        assert wait_for(lambda: feed(2) is None)

        # Nobody asks any more (hidden, paused): the feed goes quiet by itself
        feed.IDLE_AFTER = 0.05
        time.sleep(0.2)
        count = len(container.airplay.asked)
        time.sleep(0.2)
        assert len(container.airplay.asked) == count
        container.airplay.levels = ([1.0, 1.0], [1.0, 1.0])
        assert wait_for(lambda: feed(2) == ([1.0, 1.0], [1.0, 1.0]))
    finally:
        session.close()
        client.close()
        server.shutdown()
    assert session.spectrum(2) is None  # closed: never touches the socket again
    assert not any(t.name == "spectrum-feed" for t in threading.enumerate())


def test_remote_spectrum_survives_a_daemon_that_cannot_provide_it(tmp_path):
    sock_path = _short_socket_path(tmp_path)
    container, ring, _events = _make_daemon(tmp_path)
    del container.airplay  # any RPC failure must only cost the visualizer
    server = ControlServer(sock_path, container, ring)
    server.start()
    client = ControlClient(sock_path, timeout=2.0)
    session = RemoteUiSession(client)
    try:
        assert session.spectrum(4) is None
        session.spectrum._thread.join(timeout=3.0)
        assert not session.spectrum._thread.is_alive()
        assert session.spectrum(4) is None
        assert client.call("ping") == {"ok": True}
    finally:
        session.close()
        client.close()
        server.shutdown()
