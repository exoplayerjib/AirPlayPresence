from __future__ import annotations

import logging
import threading

import pytest

from textual.widgets import Checkbox, Input, Select, Static
from textual.widgets._toast import Toast

from airplay_presence.artwork import ArtworkService, InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.playback import ProgressTracker, SessionStore
from airplay_presence.presence import PresenceService
from airplay_presence.ui import tui
from airplay_presence.ui.ringlog import RingBufferHandler
from airplay_presence.ui.tui import (
    AirPlayPresenceApp,
    CoverArtCacheScreen,
    CustomButtonsScreen,
    IdlePresenceScreen,
    PresenceConfigScreen,
    UiContext,
)
from tests.fakes import FakeTunnel, make_jpeg


class _FakeAirPlayHandle:
    pid = 12345
    returncode = None
    is_embedded = True

    def poll(self):
        return None


def _make_ctx(tmp_path, events: list[str] | None = None):
    tunnel = FakeTunnel(url="https://demo.trycloudflare.com")
    local_art = InMemoryLocalArtSource(tunnel)
    local_art.update_bytes(make_jpeg())
    artwork = ArtworkService(local_art)
    progress = ProgressTracker()
    progress.set(30.0, 200.0)
    state = SessionStore(progress)
    state.set_now_playing({"title": "Pulse", "artist": "Synth", "album": "Wave"}, None)
    state.set_mode("music")
    state.set_status_line("state")
    ring = RingBufferHandler(level=logging.INFO)
    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    bridge = PresenceService("123", 5.0, dry_run=True)
    log_events = events if events is not None else []

    ctx = UiContext(
        state=state,
        ring=ring,
        bridge=bridge,
        tunnel=tunnel,
        artwork=artwork,
        config_path=config.path,
        cover_path=tmp_path / "unused.jpg",
        config=config,
        idle_config=idle_config,
        on_config_change=lambda: log_events.append("presence"),
        on_idle_change=lambda: log_events.append("idle"),
        on_buttons_change=lambda: log_events.append("buttons"),
        uxplay=(_FakeAirPlayHandle(), threading.Event()),
        local_art=local_art,
        stop_event=threading.Event(),
        dry_run=True,
    )
    return ctx, config, idle_config, state


@pytest.mark.asyncio
async def test_tui_boots_toggles_logs_opens_modals_and_quits(tmp_path):
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert app.fatal_error is None

        # Toggle log pane
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("l")
        await pilot.pause()

        # Open & close Presence Config modal
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, PresenceConfigScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Open & close Cover Art Cache modal
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CoverArtCacheScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Open & close Idle Presence modal
        await pilot.press("i")
        await pilot.pause()
        assert isinstance(app.screen, IdlePresenceScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Open & close Custom Buttons modal
        await pilot.press("b")
        await pilot.pause()
        assert isinstance(app.screen, CustomButtonsScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Quit cleanly
        await pilot.press("q")
        await pilot.pause()
        assert ctx.stop_event.is_set()


@pytest.mark.asyncio
async def test_tui_presence_modal_edits_lines_rotation_and_syncs_with_external_changes(tmp_path):
    events: list[str] = []
    ctx, config, idle_config, state = _make_ctx(tmp_path, events)
    # Seed buttons so we also verify saving presence lines preserves them
    config.set_buttons({
        "buttons_enabled": True,
        "buttons_on_music": True,
        "buttons_on_idle": False,
        "buttons": [{"enabled": True, "label": "Listen", "url": "https://example.com"}],
    })

    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, PresenceConfigScreen)

        # Verify live "SHOWING" badge highlights the active status_line ("state", index 2)
        assert str(screen.query_one("#pres-rot-live-2", Static).render()) == "SHOWING"
        assert str(screen.query_one("#pres-rot-live-0", Static).render()) == ""

        # Switch first line to custom text; blank custom text must be rejected
        screen.query_one("#pres-slot-name", Select).value = "custom"
        await pilot.pause()
        assert screen.query_one("#pres-custom-name", Input).display is True
        screen.action_save()
        await pilot.pause()
        assert config.get()["name"] == "apple music"  # unchanged on validation error

        # Fill custom text, change second line, enable rotation, disable row 0 ("name"),
        # move "state" above "details", and change interval to 60s
        screen.query_one("#pres-custom-name", Input).value = "Hi-Fi Stream"
        screen.query_one("#pres-slot-details", Select).value = "album"
        screen.query_one("#pres-rot-enable", Checkbox).value = True
        await pilot.pause()
        assert screen.query_one("#pres-status-display", Select).disabled is True

        # Uncheck row 0 ("name") -> enabled order becomes ["details", "state"]
        screen.query_one("#pres-rot-cb-0", Checkbox).value = False
        await pilot.pause()
        assert screen._rot_order == ["details", "state"]

        # Move row 1 ("state") up -> ["state", "details"]
        screen._move_rot(1, -1)
        await pilot.pause()
        assert screen._rot_order == ["state", "details"]

        screen.query_one("#pres-rot-interval", Select).value = 60
        await pilot.pause()

        screen.action_save()
        await pilot.pause()
        saved = config.get()
        assert saved["name"] == "custom:Hi-Fi Stream"
        assert saved["details"] == "album"
        assert saved["status_rotation"] is True
        assert saved["status_rotation_order"] == ["state", "details"]
        assert saved["status_rotation_interval"] == 60
        # Buttons must be preserved
        assert saved["buttons_enabled"] is True
        assert saved["buttons"][0]["label"] == "Listen"
        assert "presence" in events

        # Simulate Web UI editing config while TUI modal is open (and clean):
        # _poll_live must sync the widgets automatically.
        config.set({
            "details": "genre",
            "status_rotation": False,
            "status_display": "name",
            "status_rotation_interval": 120,
        })
        state.set_status_line("name")
        screen._poll_live()
        await pilot.pause()
        assert screen.query_one("#pres-slot-details", Select).value == "genre"
        assert screen.query_one("#pres-rot-enable", Checkbox).value is False
        assert screen.query_one("#pres-status-display", Select).disabled is False
        assert screen.query_one("#pres-status-display", Select).value == "name"
        assert screen.query_one("#pres-rot-interval", Select).value == 120

        # If user has unsaved local edits, external change must NOT clobber them
        screen.query_one("#pres-slot-details", Select).value = "artist"
        await pilot.pause()
        config.set({"details": "title"})
        screen._poll_live()
        await pilot.pause()
        assert screen.query_one("#pres-slot-details", Select).value == "artist"
        assert screen._external_notice is True

        # Reload pulls in the external value and clears the notice
        screen.action_reload()
        await pilot.pause()
        assert screen.query_one("#pres-slot-details", Select).value == "title"
        assert screen._external_notice is False

        await pilot.press("escape")
        await pilot.pause()

        # Verify IdlePresenceScreen also auto-syncs external changes when clean
        await pilot.press("i")
        await pilot.pause()
        idle_screen = app.screen
        assert isinstance(idle_screen, IdlePresenceScreen)
        idle_config.set({"enabled": True, "details": "From Web UI"})
        idle_screen._poll_external()
        await pilot.pause()
        assert idle_screen.query_one("#idle-enabled", Checkbox).value is True
        assert idle_screen.query_one("#idle-details", Input).value == "From Web UI"
        await pilot.press("escape")
        await pilot.pause()

        # Verify CustomButtonsScreen also auto-syncs external changes when clean
        await pilot.press("b")
        await pilot.pause()
        btn_screen = app.screen
        assert isinstance(btn_screen, CustomButtonsScreen)
        config.set_buttons({
            "buttons_enabled": True,
            "buttons_on_music": False,
            "buttons_on_idle": True,
            "buttons": [{"enabled": True, "label": "Synced", "url": "https://sync.example"}],
        })
        btn_screen._poll_external()
        await pilot.pause()
        assert btn_screen.query_one("#buttons-on-music", Checkbox).value is False
        assert btn_screen.query_one("#buttons-b0-label", Input).value == "Synced"
        await pilot.press("escape")
        await pilot.pause()

        await pilot.press("q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_detach_button_and_quit_behavior(tmp_path):
    # Default (non-detachable): #btn-detach hidden, D is a no-op, Q quits
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert app.query_one("#btn-detach").display is False
        await pilot.press("d")
        await pilot.pause()
        assert app.detached is False
        assert ctx.stop_event.is_set() is False
        await pilot.press("q")
        await pilot.pause()
    assert app.quit_requested is True
    assert ctx.stop_event.is_set() is True

    # Detachable mode: #btn-detach visible, D detaches without stopping daemon
    ctx2, _config2, _idle_config2, _state2 = _make_ctx(tmp_path)
    quit_calls: list[str] = []
    ctx2.detachable = True
    ctx2.on_quit = lambda: quit_calls.append("quit")
    app2 = AirPlayPresenceApp(ctx2)
    async with app2.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert app2.query_one("#btn-detach").display is True
        await pilot.press("d")
        await pilot.pause()
    assert app2.detached is True
    assert app2.quit_requested is False
    assert quit_calls == []
    assert ctx2.stop_event.is_set() is False

    # Detachable mode: Ctrl+Q (action_quit) also detaches without stopping daemon
    ctx3, _config3, _idle_config3, _state3 = _make_ctx(tmp_path)
    quit_calls3: list[str] = []
    ctx3.detachable = True
    ctx3.on_quit = lambda: quit_calls3.append("quit")
    app3 = AirPlayPresenceApp(ctx3)
    async with app3.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        await app3.action_quit()
        await pilot.pause()
    assert app3.detached is True
    assert quit_calls3 == []
    assert ctx3.stop_event.is_set() is False

    # Detachable mode: Q invokes on_quit and sets stop_event
    ctx4, _config4, _idle_config4, _state4 = _make_ctx(tmp_path)
    quit_calls4: list[str] = []
    ctx4.detachable = True
    ctx4.on_quit = lambda: quit_calls4.append("quit")
    app4 = AirPlayPresenceApp(ctx4)
    async with app4.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
    assert app4.quit_requested is True
    assert app4.detached is False
    assert quit_calls4 == ["quit"]
    assert ctx4.stop_event.is_set() is True


def _screen_text(app) -> str:
    """The rows as they are drawn, i.e. after any markup was parsed."""
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "artist"),
    [
        ("Song [feat. X]", "Artist [live]"),
        ("Bold [/b] Song", "Band [/b]"),
    ],
)
async def test_art_cache_shows_brackets_in_track_names_literally(tmp_path, title, artist):
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    assert ctx.artwork.try_local_url({"title": title, "artist": artist, "album": "Wave"})
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        assert app.fatal_error is None
        assert isinstance(app.screen, CoverArtCacheScreen)
        text = _screen_text(app)
        assert title in text
        assert artist in text


class _FailingWebUI:
    """Web UI stand-in whose launch raises, or only leaves `last_error` behind."""

    enabled = True
    running = False
    browser_allowed = True
    port = 8080
    url = "http://127.0.0.1:8080"

    def __init__(self, exc: Exception | None = None, last_error: str | None = None) -> None:
        self._exc = exc
        self.last_error = last_error

    def launch(self) -> str | None:
        if self._exc is not None:
            raise self._exc
        return None


class _FixedArtSource:
    """Search source that answers every lookup with the same URL."""

    def __init__(self, url: str) -> None:
        self._url = url

    def lookup(self, title: str, artist: str) -> str:
        return self._url


async def _toast_text(app, pilot) -> str:
    # a toast is mounted a few messages after notify()
    for _ in range(3):
        await pilot.pause()
    assert app.fatal_error is None
    return "\n".join(toast.render().plain for toast in app.screen.query(Toast))


@pytest.mark.asyncio
async def test_web_ui_launch_exception_toast_is_not_parsed_as_markup(tmp_path):
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    ctx.webui = _FailingWebUI(exc=OSError("no such file: /srv/[b]music[/b]/[/b]"))
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("w")
        text = await _toast_text(app, pilot)
        assert "web UI failed: no such file: /srv/[b]music[/b]/[/b]" in text


@pytest.mark.asyncio
async def test_web_ui_bind_error_toast_is_not_parsed_as_markup(tmp_path):
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    ctx.webui = _FailingWebUI(last_error="refused by [b]policy[/b] [/b]")
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("w")
        text = await _toast_text(app, pilot)
        assert "could not bind port 8080 (refused by [b]policy[/b] [/b])" in text


@pytest.mark.asyncio
async def test_copied_idle_path_toast_is_not_parsed_as_markup(tmp_path, monkeypatch):
    monkeypatch.setattr(tui, "copy_to_system_clipboard", lambda text: True)
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    # "[b]" followed by a separator reads as a stray closing tag further along
    path = tmp_path / "[b]" / "[" / "b]" / "idle-presence.conf"
    ctx.idle_config = IdlePresenceConfig(path)
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 50), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        assert isinstance(app.screen, IdlePresenceScreen)
        app.screen.action_copy_path()
        assert f"copied {path}" in await _toast_text(app, pilot)


@pytest.mark.asyncio
async def test_copied_art_url_toast_is_not_parsed_as_markup(tmp_path, monkeypatch):
    monkeypatch.setattr(tui, "copy_to_system_clipboard", lambda text: True)
    ctx, _config, _idle_config, _state = _make_ctx(tmp_path)
    url = "https://art.example/[b]x[/b]/[/b].jpg"
    ctx.artwork = ArtworkService(InMemoryLocalArtSource(ctx.tunnel), deezer=_FixedArtSource(url))
    assert ctx.artwork.url_for({"title": "Pulse", "artist": "Synth"}, wait=False) == url
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 50), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        app.screen.action_copy_row()
        assert f"copied {url}" in await _toast_text(app, pilot)


@pytest.mark.asyncio
async def test_refused_custom_presence_save_says_why(tmp_path):
    ctx, _config, idle_config, _state = _make_ctx(tmp_path)
    before = idle_config.get()
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 50), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        assert isinstance(app.screen, IdlePresenceScreen)
        app.screen.query_one("#idle-image", Input).value = "https://cdn.example/" + "x" * 280
        app.screen.action_save()
        text = await _toast_text(app, pilot)
        assert "image URL is 300 characters long, the limit is 256" in " ".join(text.split())
    assert idle_config.get() == before
