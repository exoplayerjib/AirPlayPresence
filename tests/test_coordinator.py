from __future__ import annotations

from pypresence import StatusDisplayType

from airplay_presence.artwork import ArtworkService, InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.constants import PAUSE_TIMEOUT, TUNNEL_GATE_REASON
from airplay_presence.core.events import (
    ConfigUpdated,
    CoverArtReceived,
    DiscordActivated,
    PlaybackStateChanged,
    ProgressUpdated,
    TrackChanged,
    TunnelStateChanged,
)
from airplay_presence.core.models import TrackMetadata, TunnelSnapshot
from airplay_presence.orchestrator import PresenceCoordinator
from airplay_presence.playback import ProgressTracker, SessionStore
from tests.fakes import FakeClock, FakeTunnel, make_jpeg


class _RecordingBridge:
    def __init__(self, activated: bool = True, clock: FakeClock | None = None) -> None:
        self.min_interval = 5.0
        self.dry_run = True
        self.activated = activated
        self.ipc_open = activated
        self._clock = clock or FakeClock()
        self._last_send = 0.0
        self.updates: list[tuple[dict, float | None, bool]] = []
        self.clears = 0

    def allow_ipc(self, reason: str = "") -> bool:
        if self.ipc_open:
            return False
        self.ipc_open = True
        return True

    def activate(self, reason: str = "") -> bool:
        newly = not self.activated
        self.activated = True
        self.ipc_open = True
        return newly

    def update(self, payload: dict, throttle: float | None = None, force: bool = False) -> None:
        self.updates.append((dict(payload), throttle, force))
        self._last_send = self._clock.monotonic()

    def clear(self) -> None:
        self.clears += 1

    def idle_for(self) -> float:
        return self._clock.monotonic() - self._last_send


class _RecordingMpris:
    def __init__(self) -> None:
        self.publishes: list[tuple[dict | None, str | None, bool]] = []

    def publish(self, meta, image_url, paused: bool) -> None:
        self.publishes.append((meta, image_url, paused))


def _make_coordinator(tmp_path, *, activated: bool = True, idle_enabled: bool = False, tunnel_url: str | None = "https://t1.trycloudflare.com"):
    clock = FakeClock()
    tunnel = FakeTunnel(url=tunnel_url, ready=tunnel_url is not None)
    local_art = InMemoryLocalArtSource(tunnel, clock=clock)
    artwork = ArtworkService(local_art, clock=clock)
    progress = ProgressTracker(clock=clock)
    state = SessionStore(progress)
    config = PresenceConfig(tmp_path / "config.json")
    idle_config = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    if idle_enabled:
        idle_config.set({"enabled": True, "name": "IdleApp", "details": "Waiting", "state": "Ready"})
    bridge = _RecordingBridge(activated=activated, clock=clock)
    mpris = _RecordingMpris()
    coord = PresenceCoordinator(
        bridge=bridge,
        artwork=artwork,
        local_art=local_art,
        config=config,
        idle_config=idle_config,
        tunnel=tunnel,
        state=state,
        progress=progress,
        mpris=mpris,
        clock=clock,
    )
    return coord, clock, tunnel, local_art, bridge, mpris, config, idle_config, state


def test_track_cover_heartbeat_rotation_pause_and_resume(tmp_path):
    coord, clock, _tunnel, _local_art, bridge, mpris, config, idle_config, state = _make_coordinator(
        tmp_path, idle_enabled=True
    )
    config.set({"status_rotation": True, "status_rotation_order": ["name", "details", "state"], "status_rotation_interval": 10})
    coord.startup()
    assert len(bridge.updates) == 1
    assert state.snapshot()["mode"] == "fallback:idle"

    # Progress arrives, then track starts
    coord.handle_event(ProgressUpdated(10.0, 200.0))
    coord.handle_event(TrackChanged(TrackMetadata(title="Track 1", artist="Artist 1", album="Album 1")))
    assert state.snapshot()["playing"] is True
    assert bridge.updates[-1][0]["details"] == "Track 1"
    assert "large_image" not in bridge.updates[-1][0]

    # Live cover art arrives -> immediately attaches with force=True
    coord.handle_event(CoverArtReceived(make_jpeg(2300)))
    assert "large_image" in bridge.updates[-1][0]
    assert bridge.updates[-1][2] is True
    assert mpris.publishes[-1][1] is not None

    # Heartbeat after quiet + rotation interval steps member-list line
    clock.advance(10.0)
    coord.handle_event(ProgressUpdated(20.0, 200.0))
    coord.tick()
    assert bridge.updates[-1][0]["status_display_type"] == StatusDisplayType.DETAILS

    # Pause watchdog clears music and shows idle fallback (never touches MPRIS with idle!)
    mpris_before = len(mpris.publishes)
    clock.advance(PAUSE_TIMEOUT + 1.0)
    coord.tick()
    assert state.snapshot()["paused"] is True
    assert state.snapshot()["mode"] == "fallback:paused"
    assert mpris.publishes[-1][2] is True  # paused real track
    assert len(mpris.publishes) == mpris_before + 1

    # Resume restores presence when progress advances >= 0.5s
    coord.handle_event(ProgressUpdated(21.0, 200.0))
    coord.tick()  # records last_seen_position
    coord.handle_event(ProgressUpdated(22.0, 200.0))
    coord.tick()
    assert state.snapshot()["playing"] is True
    assert state.snapshot()["mode"] == "music"


def test_pre_tunnel_staging_and_activation_on_ready(tmp_path):
    coord, clock, tunnel, _local_art, bridge, mpris, _config, idle_config, state = _make_coordinator(
        tmp_path, activated=False, idle_enabled=True, tunnel_url=None
    )
    coord.startup()
    coord.handle_event(ProgressUpdated(5.0, 180.0))
    coord.handle_event(TrackChanged(TrackMetadata(title="Staged Song", artist="Artist", album="Album")))
    assert state.snapshot()["mode"] == "fallback:pre-tunnel"
    assert bridge.updates[-1][0]["name"] == "IdleApp"
    assert mpris.publishes[-1][0]["title"] == "Staged Song"

    # Tunnel becomes ready and gate opens
    tunnel.set_url("https://live.trycloudflare.com", ready=True, status="ready")
    bridge.activate(TUNNEL_GATE_REASON)
    coord.handle_event(TunnelStateChanged(tunnel.typed_snapshot() if hasattr(tunnel, "typed_snapshot") else TunnelSnapshot(True, "ready", tunnel.url, tunnel.generation, True, 8081)))
    coord.handle_event(DiscordActivated(reason=TUNNEL_GATE_REASON))
    assert state.snapshot()["mode"] == "music"
    assert bridge.updates[-1][0]["details"] == "Staged Song"


def test_seek_and_buttons_refresh_and_idle_heartbeat(tmp_path):
    coord, clock, _tunnel, _local_art, bridge, _mpris, config, idle_config, state = _make_coordinator(
        tmp_path, idle_enabled=True
    )
    coord.startup()
    # Idle heartbeat MUST pass force=True
    clock.advance(6.0)
    coord.tick()
    assert bridge.updates[-1][2] is True

    # Start track and trigger genuine 2-stage seek
    coord.handle_event(ProgressUpdated(10.0, 200.0))
    coord.handle_event(TrackChanged(TrackMetadata(title="Seekable", artist="Artist")))
    clock.advance(1.0)
    coord.handle_event(ProgressUpdated(80.0, 200.0))
    clock.advance(1.0)
    coord.handle_event(ProgressUpdated(81.0, 200.0))
    count_before = len(bridge.updates)
    coord.tick()
    assert len(bridge.updates) == count_before + 1
    assert bridge.updates[-1][2] is True  # seek forces update

    # Buttons live refresh repaints active music immediately
    config.set_buttons({
        "buttons_enabled": True,
        "buttons_on_music": True,
        "buttons_on_idle": False,
        "buttons": [{"enabled": True, "label": "Open", "url": "https://example.com"}],
    })
    coord.handle_event(ConfigUpdated(kind="buttons"))
    assert bridge.updates[-1][0]["buttons"] == [{"label": "Open", "url": "https://example.com"}]

    # Stop event switches to idle
    coord.handle_event(PlaybackStateChanged("stopped"))
    assert state.snapshot()["mode"] == "fallback:idle"
