from __future__ import annotations

import logging
import threading

import pytest

from airplay_presence.artwork import ArtworkService, InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.playback import ProgressTracker, SessionStore
from airplay_presence.presence import PresenceService
from airplay_presence.ui.ringlog import RingBufferHandler
from airplay_presence.ui.tui import (
    AirPlayPresenceApp,
    CoverArtCacheScreen,
    CustomButtonsScreen,
    IdlePresenceScreen,
    UiContext,
)
from tests.fakes import FakeTunnel, make_jpeg


class _FakeAirPlayHandle:
    pid = 12345
    returncode = None
    is_embedded = True

    def poll(self):
        return None


@pytest.mark.asyncio
async def test_tui_boots_toggles_logs_opens_modals_and_quits(tmp_path):
    tunnel = FakeTunnel(url="https://demo.trycloudflare.com")
    local_art = InMemoryLocalArtSource(tunnel)
    local_art.update_bytes(make_jpeg())
    artwork = ArtworkService(local_art)
    progress = ProgressTracker()
    progress.set(30.0, 200.0)
    state = SessionStore(progress)
    state.set_now_playing({"title": "Pulse", "artist": "Synth", "album": "Wave"}, None)
    state.set_mode("music")
    ring = RingBufferHandler(level=logging.INFO)
    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    bridge = PresenceService("123", 5.0, dry_run=True)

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
        uxplay=(_FakeAirPlayHandle(), threading.Event()),
        local_art=local_art,
        stop_event=threading.Event(),
        dry_run=True,
    )
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert app.fatal_error is None

        # Toggle log pane
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("l")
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
