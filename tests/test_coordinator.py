from __future__ import annotations

import threading
import time

import pytest
from pypresence import StatusDisplayType

from airplay_presence.artwork import ArtworkService, InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig, PresenceConfig
from airplay_presence.constants import PAUSE_TIMEOUT, TUNNEL_GATE_REASON
from airplay_presence.core.bus import EventBus
from airplay_presence.core.clock import SystemClock
from airplay_presence.core.events import (
    ArtworkResolved,
    ClientConnectionChanged,
    ConfigUpdated,
    CoverArtReceived,
    DiscordActivated,
    PlaybackStateChanged,
    ProgressUpdated,
    TrackChanged,
    TunnelStateChanged,
)
from airplay_presence.core.models import TrackMetadata, TunnelSnapshot
from airplay_presence.orchestrator import CoordinatorRunner, PresenceCoordinator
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

    def close(self) -> None:
        pass

    def idle_for(self) -> float:
        return self._clock.monotonic() - self._last_send


class _RecordingMpris:
    def __init__(self) -> None:
        self.publishes: list[tuple[dict | None, str | None, bool]] = []

    def publish(self, meta, image_url, paused: bool) -> None:
        self.publishes.append((meta, image_url, paused))


def _make_coordinator(tmp_path, *, activated: bool = True, idle_enabled: bool = False, tunnel_url: str | None = "https://t1.trycloudflare.com", debounce: float = 0.0, clock=None):
    clock = clock or FakeClock()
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
        debounce_delay=debounce,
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


def _track(title: str, album: str | None = None, **fields) -> TrackChanged:
    return TrackChanged(
        TrackMetadata(title=title, artist="Artist", album=album or f"{title} album", **fields)
    )


def _run(coord, clock, seconds: float, position: float | None = None, duration: float = 200.0) -> None:
    """Tick every 0.1s like the runner; with ``position``, also print progress once a second."""
    for step in range(round(seconds * 10)):
        if position is not None and step % 10 == 0:
            coord.handle_event(ProgressUpdated(position + step / 10, duration))
        coord.tick()
        clock.advance(0.1)


def _titles(bridge) -> list[str | None]:
    return [payload.get("details") for payload, _throttle, _force in bridge.updates]


@pytest.mark.parametrize("print_first", [False, True])
@pytest.mark.parametrize("after_song", [True, False])
def test_quick_skips_publish_only_the_last_track_with_its_timer(tmp_path, print_first, after_song):
    coord, clock, _tunnel, _art, bridge, mpris, _config, _idle, state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    if after_song:
        coord.handle_event(_track("Before"))
        _run(coord, clock, 10.0, position=0.0, duration=240.0)
        assert "Before" in _titles(bridge)
    sent = len(bridge.updates)

    for n in range(1, 5):
        events = [_track(f"Skip {n}"), ProgressUpdated(0.0, 180.0 + n * 10)]
        for event in reversed(events) if print_first else events:
            coord.handle_event(event)
        # everything but Discord follows each skip at once
        assert mpris.publishes[-1][0]["title"] == f"Skip {n}"
        assert state.snapshot()["title"] == f"Skip {n}"
        _run(coord, clock, 0.4)
    skipped_at = clock.time() - 0.4
    _run(coord, clock, 1.0, position=0.4, duration=220.0)
    assert len(bridge.updates) == sent
    _run(coord, clock, 2.5, position=1.4, duration=220.0)

    assert _titles(bridge)[sent:] == ["Skip 4"]
    payload = bridge.updates[-1][0]
    assert abs(payload["start"] - skipped_at) <= 1
    assert abs(payload["end"] - payload["start"] - 220) <= 1


def test_skipped_cover_never_reaches_another_track(tmp_path):
    coord, clock, _tunnel, local_art, bridge, mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    coord.handle_event(_track("One"))
    request_seq = local_art.active_seq
    coord.handle_event(CoverArtReceived(make_jpeg(2300)))
    first_cover = mpris.publishes[-1][1]
    assert first_cover is not None
    _run(coord, clock, 0.5)
    coord.handle_event(_track("Two"))
    assert local_art.is_stale(request_seq)  # a lookup still running for One is dropped
    coord.handle_event(ArtworkResolved(key=("One", "Artist"), url="https://example.com/one.jpg"))
    assert mpris.publishes[-1][1] is None
    assert coord.artwork.cached_url({"title": "Two", "artist": "Artist"}) is None

    _run(coord, clock, 0.5)
    coord.handle_event(CoverArtReceived(make_jpeg(2600)))
    second_cover = mpris.publishes[-1][1]
    assert second_cover not in (None, first_cover)
    _run(coord, clock, 1.5, position=0.0)
    assert _titles(bridge) == ["Two"]
    assert bridge.updates[0][0]["large_image"].startswith(second_cover)


def test_cover_received_while_paused_is_not_left_for_the_next_track(tmp_path):
    coord, clock, _tunnel, _art, _bridge, mpris, _config, _idle, _state = _make_coordinator(
        tmp_path
    )
    coord.handle_event(_track("One"))
    coord.handle_event(PlaybackStateChanged("paused"))
    coord.handle_event(CoverArtReceived(make_jpeg(2300)))
    coord.handle_event(_track("Two"))
    assert mpris.publishes[-1][0]["title"] == "Two"
    assert mpris.publishes[-1][1] is None
    assert coord.artwork.cached_url({"title": "Two", "artist": "Artist"}) is None


def test_previous_payload_stays_untouched_while_a_track_waits(tmp_path):
    # longer than HEARTBEAT_QUIET and the heartbeat cadence, so both could re-send it
    coord, clock, tunnel, _art, bridge, _mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=8.0
    )
    coord.handle_event(_track("Old"))
    _run(coord, clock, 9.0, position=0.0)
    sent = len(bridge.updates)
    assert sent == 1
    coord.handle_event(_track("New"))
    coord.handle_event(CoverArtReceived(make_jpeg(2300)))
    _run(coord, clock, 4.0, position=0.0, duration=180.0)
    tunnel.set_url("https://t2.trycloudflare.com")
    coord.handle_event(TunnelStateChanged(TunnelSnapshot(True, "ready", tunnel.url, tunnel.generation, True, 8081)))
    _run(coord, clock, 3.9, position=4.0, duration=180.0)
    assert len(bridge.updates) == sent
    _run(coord, clock, 0.5, position=8.0, duration=180.0)
    assert _titles(bridge)[sent:] == ["New"]
    assert bridge.updates[-1][0]["large_image"].startswith("https://t2.")


@pytest.mark.parametrize(
    "event",
    [
        PlaybackStateChanged("stopped"),
        PlaybackStateChanged("paused"),
        ClientConnectionChanged(connected=False),
        TrackChanged(None),
    ],
)
def test_nothing_is_published_when_playback_ends_during_the_wait(tmp_path, event):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    coord.handle_event(_track("Gone"))
    _run(coord, clock, 1.0, position=0.0)
    coord.handle_event(event)
    _run(coord, clock, 4.0)
    assert bridge.updates == []


def test_repeated_metadata_updates_fields_without_extending_the_wait(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, config, _idle, _state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    config.set({"details": "title", "state": "genre"})
    coord.handle_event(_track("Song"))
    for _ in range(3):
        _run(coord, clock, 0.4)
        coord.handle_event(_track("Song", genre="Jazz"))
    assert bridge.updates == []
    _run(coord, clock, 0.5)
    assert _titles(bridge) == ["Song"]
    assert bridge.updates[0][0]["state"] == "Jazz"


def test_short_debounce_waits_for_the_first_print_but_not_forever(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=0.2
    )
    coord.handle_event(_track("Prompt"))
    _run(coord, clock, 0.5)
    assert bridge.updates == []
    coord.handle_event(ProgressUpdated(0.0, 200.0))
    coord.tick()
    assert _titles(bridge) == ["Prompt"]
    assert "start" in bridge.updates[0][0]

    coord.handle_event(_track("Late"))
    _run(coord, clock, 1.2)
    assert _titles(bridge) == ["Prompt", "Late"]
    assert "start" not in bridge.updates[-1][0]
    coord.handle_event(ProgressUpdated(0.0, 180.0))
    coord.tick()
    assert _titles(bridge) == ["Prompt", "Late", "Late"]
    assert "start" in bridge.updates[-1][0]


def test_skipping_away_and_back_is_not_mistaken_for_no_change(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    coord.handle_event(_track("Home"))
    _run(coord, clock, 4.0, position=0.0)
    coord.handle_event(_track("Away"))
    _run(coord, clock, 0.5, position=0.0, duration=180.0)
    coord.handle_event(_track("Home"))
    _run(coord, clock, 2.0, position=0.0)
    assert _titles(bridge) == ["Home", "Home"]
    # same text and picture as what Discord shows, so only force carries the new timer
    assert bridge.updates[-1][2] is True


def test_repaint_requests_do_not_publish_a_waiting_track_early(tmp_path):
    coord, clock, tunnel, _art, bridge, _mpris, config, idle_config, state = _make_coordinator(
        tmp_path, activated=False, idle_enabled=True, tunnel_url=None, debounce=1.5
    )
    coord.startup()
    sent = len(bridge.updates)
    coord.handle_event(_track("Waiting"))
    _run(coord, clock, 0.5, position=0.0)
    tunnel.set_url("https://live.trycloudflare.com")
    bridge.activate(TUNNEL_GATE_REASON)
    coord.handle_event(TunnelStateChanged(TunnelSnapshot(True, "ready", tunnel.url, tunnel.generation, True, 8081)))
    coord.handle_event(DiscordActivated(reason=TUNNEL_GATE_REASON))
    config.set({"details": "title", "state": "custom:Edited"})
    coord.handle_event(ConfigUpdated(kind="presence"))
    config.set_buttons({
        "buttons_enabled": True,
        "buttons": [{"enabled": True, "label": "Open", "url": "https://example.com"}],
    })
    coord.handle_event(ConfigUpdated(kind="buttons"))
    idle_config.set({"enabled": True, "name": "Edited idle"})
    coord.handle_event(ConfigUpdated(kind="idle"))
    _run(coord, clock, 0.8)
    assert len(bridge.updates) == sent
    _run(coord, clock, 1.0, position=1.3)
    assert len(bridge.updates) == sent + 1
    payload = bridge.updates[-1][0]
    assert (payload["details"], payload["state"]) == ("Waiting", "Edited")
    assert payload["buttons"] == [{"label": "Open", "url": "https://example.com"}]
    assert state.snapshot()["mode"] == "music"


def test_seek_sends_one_forced_update_and_never_clears(tmp_path):
    coord, clock, _tunnel, _art, bridge, mpris, _config, _idle, state = _make_coordinator(tmp_path)
    coord.handle_event(PlaybackStateChanged("playing"))
    coord.handle_event(ProgressUpdated(0.0, 200.0))
    coord.handle_event(_track("Seekable"))
    _run(coord, clock, 3.0, position=1.0)
    sent = len(bridge.updates)

    coord.handle_event(PlaybackStateChanged("flushed"))
    _run(coord, clock, 0.5)
    seek_time = clock.time()
    _run(coord, clock, 2.0, position=120.0)
    assert bridge.clears == 0
    assert state.snapshot()["playing"] is True
    assert not any(paused for _meta, _url, paused in mpris.publishes)
    assert [force for _payload, _throttle, force in bridge.updates[sent:]] == [True]
    assert abs(bridge.updates[-1][0]["start"] - (seek_time - 120)) <= 1


@pytest.mark.parametrize("print_first", [False, True])
def test_pause_and_resume_send_once(tmp_path, print_first):
    coord, clock, _tunnel, _art, bridge, mpris, _config, _idle, state = _make_coordinator(tmp_path)
    coord.handle_event(PlaybackStateChanged("playing"))
    coord.handle_event(ProgressUpdated(30.0, 200.0))
    coord.handle_event(_track("Held"))
    _run(coord, clock, 1.0, position=31.0)
    coord.handle_event(PlaybackStateChanged("flushed"))
    _run(coord, clock, 2.0)
    assert bridge.clears == 0
    coord.handle_event(PlaybackStateChanged("paused"))
    assert bridge.clears == 1
    assert state.snapshot()["paused"] is True
    assert mpris.publishes[-1][2] is True
    if not print_first:
        _run(coord, clock, 60.0)

    sent = len(bridge.updates)
    resumed_at = clock.time()
    if print_first:
        _run(coord, clock, 1.5, position=31.0)
        coord.handle_event(PlaybackStateChanged("playing"))
    else:
        coord.handle_event(PlaybackStateChanged("playing"))
        _run(coord, clock, 1.5, position=31.0)
    _run(coord, clock, 2.0, position=32.5)
    assert _titles(bridge)[sent:] == ["Held"]
    assert abs(bridge.updates[-1][0]["start"] - (resumed_at - 31)) <= 1
    assert state.snapshot()["playing"] is True


def test_resume_survives_the_gap_before_the_first_print(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, state = _make_coordinator(tmp_path)
    coord.handle_event(PlaybackStateChanged("playing"))
    coord.handle_event(_track("Held"))
    _run(coord, clock, 3.0, position=30.0)
    coord.handle_event(PlaybackStateChanged("paused"))
    _run(coord, clock, 60.0)
    clears, sent = bridge.clears, len(bridge.updates)

    # "playing" comes with the first packet, the next print only with the 1s timer
    coord.handle_event(PlaybackStateChanged("playing"))
    _run(coord, clock, 0.9)
    _run(coord, clock, 3.0, position=33.0)
    assert bridge.clears == clears
    assert _titles(bridge)[sent:] == ["Held"]
    assert state.snapshot()["playing"] is True

    # the watchdog is only postponed: prints that never come still end it
    _run(coord, clock, PAUSE_TIMEOUT + 0.5)
    assert bridge.clears == clears + 1


def test_metadata_repeated_while_paused_does_not_show_the_track_as_playing(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, state = _make_coordinator(tmp_path)
    coord.handle_event(_track("Held"))
    coord.handle_event(PlaybackStateChanged("paused"))
    sent = len(bridge.updates)
    coord.handle_event(_track("Held"))
    assert len(bridge.updates) == sent
    assert state.snapshot()["paused"] is True
    coord.handle_event(PlaybackStateChanged("playing"))
    assert len(bridge.updates) == sent + 1


@pytest.mark.parametrize("audio_known", [False, True])
def test_radio_after_a_song_stays_up_and_comes_back(tmp_path, audio_known):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    if audio_known:
        coord.handle_event(PlaybackStateChanged("playing"))
    coord.handle_event(_track("Song"))
    _run(coord, clock, 10.0, position=0.0)
    coord.handle_event(_track("Radio"))
    clock.advance(0.3)
    # the receiver's 1s timer may still report the song once more
    coord.handle_event(ProgressUpdated(10.3, 200.0))
    _run(coord, clock, 60.0)
    assert bridge.clears == 0
    assert state.snapshot()["playing"] is True
    assert bridge.updates[-1][0]["details"] == "Radio"
    assert "start" not in bridge.updates[-1][0]

    coord.handle_event(PlaybackStateChanged("paused"))
    assert state.snapshot()["paused"] is True
    _run(coord, clock, 30.0)
    sent = len(bridge.updates)
    coord.handle_event(PlaybackStateChanged("playing"))
    assert _titles(bridge)[sent:] == ["Radio"]
    assert state.snapshot()["playing"] is True


def test_track_skipped_to_while_paused_is_eventually_cleared(tmp_path):
    coord, clock, _tunnel, _art, bridge, mpris, _config, _idle, state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    coord.handle_event(PlaybackStateChanged("playing"))
    coord.handle_event(_track("Song"))
    _run(coord, clock, 5.0, position=0.0)
    coord.handle_event(PlaybackStateChanged("paused"))
    _run(coord, clock, 20.0)
    clears = bridge.clears
    coord.handle_event(_track("Next"))
    _run(coord, clock, PAUSE_TIMEOUT + 0.5)
    assert bridge.clears == clears + 1
    assert state.snapshot()["paused"] is True
    assert mpris.publishes[-1][0]["title"] == "Next"
    assert mpris.publishes[-1][2] is True
    sent = len(bridge.updates)
    coord.handle_event(PlaybackStateChanged("playing"))
    assert _titles(bridge)[sent:] == ["Next"]


def test_radio_staged_before_the_tunnel_publishes_when_the_gate_opens(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, state = _make_coordinator(
        tmp_path, activated=False, tunnel_url=None
    )
    coord.handle_event(_track("Radio"))
    _run(coord, clock, 30.0)
    assert bridge.updates == []
    bridge.activate(TUNNEL_GATE_REASON)
    coord.handle_event(DiscordActivated(reason=TUNNEL_GATE_REASON))
    assert _titles(bridge) == ["Radio"]
    assert state.snapshot()["mode"] == "music"


def test_gate_opening_does_not_publish_a_paused_track(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, state = _make_coordinator(
        tmp_path, activated=False, tunnel_url=None
    )
    coord.handle_event(ProgressUpdated(10.0, 200.0))
    coord.handle_event(_track("Held"))
    coord.handle_event(PlaybackStateChanged("paused"))
    bridge.activate(TUNNEL_GATE_REASON)
    coord.handle_event(DiscordActivated(reason=TUNNEL_GATE_REASON))
    assert bridge.updates == []
    assert state.snapshot()["paused"] is True


def test_reconnecting_mid_song_gets_a_timer(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, _idle, _state = _make_coordinator(
        tmp_path, debounce=1.5
    )
    coord.handle_event(_track("Song"))
    _run(coord, clock, 5.0, position=60.0)
    coord.handle_event(PlaybackStateChanged("stopped"))
    coord.handle_event(ClientConnectionChanged(connected=False))
    _run(coord, clock, 3.0)
    sent = len(bridge.updates)
    coord.handle_event(_track("Song"))
    _run(coord, clock, 3.0, position=70.0)
    assert _titles(bridge)[sent:] == ["Song"]
    assert "start" in bridge.updates[-1][0]


def test_idle_edit_reloaded_by_another_reader_still_publishes_once(tmp_path):
    coord, clock, _tunnel, _art, bridge, _mpris, _config, idle_config, _state = _make_coordinator(
        tmp_path, idle_enabled=True
    )
    coord.startup()
    _run(coord, clock, 0.5)
    sent = len(bridge.updates)
    text = idle_config.path.read_text(encoding="utf-8")
    idle_config.path.write_text(text.replace("IdleApp", "Edited by hand"), encoding="utf-8")
    assert idle_config.reload_if_changed() is True  # an open TUI or web page got there first
    _run(coord, clock, 2.0)
    assert [payload["name"] for payload, _t, _f in bridge.updates[sent:]] == ["Edited by hand"]


@pytest.mark.parametrize("tick_first", [False, True])
def test_idle_save_through_the_ui_publishes_once(tmp_path, tick_first):
    coord, _clock, _tunnel, _art, bridge, _mpris, _config, idle_config, _state = _make_coordinator(
        tmp_path, idle_enabled=True
    )
    coord.startup()
    sent = len(bridge.updates)
    idle_config.set({"enabled": True, "name": "Saved"})
    if tick_first:
        coord.tick()
    coord.handle_event(ConfigUpdated(kind="idle"))
    coord.tick()
    assert [payload["name"] for payload, _t, _f in bridge.updates[sent:]] == ["Saved"]


def _start_runner(tmp_path, debounce: float):
    clock = SystemClock()
    made = _make_coordinator(tmp_path, debounce=debounce, clock=clock)
    bus = EventBus()
    stop = threading.Event()
    runner = CoordinatorRunner(made[0], bus, stop)
    runner.start()
    return made[0], made[4], bus, stop, runner


def test_runner_collapses_a_real_burst(tmp_path):
    coord, bridge, bus, stop, runner = _start_runner(tmp_path, debounce=0.4)
    try:
        for n in range(1, 5):
            bus.publish(_track(f"Skip {n}"))
            bus.publish(ProgressUpdated(0.0, 180.0 + n * 10))
            time.sleep(0.15)
        assert bridge.updates == []
        time.sleep(0.6)
        assert _titles(bridge) == ["Skip 4"]
        payload = bridge.updates[0][0]
        assert abs(payload["end"] - payload["start"] - 220) <= 1
    finally:
        stop.set()
        runner.join()


def test_runner_ticks_through_a_steady_stream_of_events(tmp_path):
    coord, bridge, bus, stop, runner = _start_runner(tmp_path, debounce=0.3)
    ticks: list[float] = []
    tick = coord.tick
    coord.tick = lambda: (ticks.append(time.monotonic()), tick())
    try:
        bus.publish(_track("Busy"))
        started = time.monotonic()
        while time.monotonic() - started < 1.5:
            bus.publish(ProgressUpdated(time.monotonic() - started, 200.0))
            time.sleep(0.02)
        assert _titles(bridge) == ["Busy"]
        assert len(ticks) >= 4
    finally:
        stop.set()
        runner.join()
