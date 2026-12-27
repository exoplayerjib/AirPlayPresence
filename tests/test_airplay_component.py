from __future__ import annotations

import struct

import pytest

from airplay_presence.airplay import (
    AirPlayCallbacks,
    AirPlayComponent,
    FileReplayBackend,
    NativeAirPlayBackend,
)
from airplay_presence.cli import parse_args
from airplay_presence.core import (
    ClientConnectionChanged,
    CoverArtReceived,
    EventBus,
    PlaybackStateChanged,
    ProgressUpdated,
    TrackChanged,
)
from tests.fakes import FakeAirPlayBackend, make_jpeg


def _mlit_title(title: str, artist: str = "") -> bytes:
    body = struct.pack(">4sI", b"minm", len(title)) + title.encode()
    if artist:
        body += struct.pack(">4sI", b"asar", len(artist)) + artist.encode()
    return struct.pack(">4sI", b"mlit", len(body)) + body


def test_airplay_component_emits_typed_events():
    bus = EventBus()
    events = []
    bus.subscribe_all(events.append)

    backend = FakeAirPlayBackend(mode="native", port=7000)
    comp = AirPlayComponent(backend, bus)
    comp.start()
    assert comp.is_running
    assert comp.status().mode == "native"
    assert comp.status().port == 7000

    assert backend.callbacks is not None
    backend.callbacks.on_connection(True, "iPhone")
    backend.callbacks.on_metadata(_mlit_title("Intro", "The xx"))
    jpeg = make_jpeg()
    backend.callbacks.on_cover_art(jpeg)
    backend.callbacks.on_progress(12.5, 180.0)
    backend.callbacks.on_playback_state("playing")

    comp.stop()
    assert not comp.is_running
    assert backend.stop_calls == 1

    assert isinstance(events[0], ClientConnectionChanged)
    assert events[0].connected is True and events[0].client_name == "iPhone"
    assert isinstance(events[1], TrackChanged)
    assert events[1].metadata is not None and events[1].metadata.title == "Intro"
    assert isinstance(events[2], CoverArtReceived)
    assert events[2].data == jpeg
    assert isinstance(events[3], ProgressUpdated)
    assert events[3].position == 12.5 and events[3].duration == 180.0
    assert isinstance(events[4], PlaybackStateChanged)
    assert events[4].state == "playing"


def test_airplay_component_empty_dmap_clears_track():
    bus = EventBus()
    tracks = []
    bus.subscribe(TrackChanged, tracks.append)

    backend = FakeAirPlayBackend()
    comp = AirPlayComponent(backend, bus)
    comp.start()
    backend.callbacks.on_metadata(b"")
    assert tracks == [TrackChanged(metadata=None)]
    comp.stop()


def test_file_replay_backend_polls_meta_and_cover(tmp_path):
    meta_path = tmp_path / "meta.txt"
    image_path = tmp_path / "cover.jpg"
    meta_path.write_text("Title: Song A\nArtist: Artist A\n", encoding="utf-8")
    jpeg = make_jpeg()
    image_path.write_bytes(jpeg)

    bus = EventBus()
    events = []
    bus.subscribe_all(events.append)

    backend = FileReplayBackend(meta_path, image_path, poll_interval=0.05)
    comp = AirPlayComponent(backend, bus)
    # Run poll_once synchronously for determinism
    backend.poll_once(comp._callbacks)

    assert any(isinstance(e, TrackChanged) and e.metadata and e.metadata.title == "Song A" for e in events)
    assert any(isinstance(e, CoverArtReceived) and e.data == jpeg for e in events)

    # Deleting meta file emits TrackChanged(None)
    meta_path.unlink()
    events.clear()
    backend.poll_once(comp._callbacks)
    assert events == [TrackChanged(metadata=None)]


def test_native_backend_audio_sync_and_delay_validation():
    backend = NativeAirPlayBackend(name="Test")
    assert backend.audio_sync is True
    assert backend.audio_delay_ms == 0.0

    unsynced = NativeAirPlayBackend(name="Test", audio_sync=False)
    assert unsynced.audio_sync is False

    tuned = NativeAirPlayBackend(name="Test", audio_sync=True, audio_delay_ms=-125.5)
    assert tuned.audio_sync is True
    assert tuned.audio_delay_ms == pytest.approx(-125.5)

    tuned.set_audio_delay_ms(30.25)
    assert tuned.audio_delay_ms == pytest.approx(30.25)

    for bad in (1500.0, -1000.1, float("nan"), float("-inf")):
        with pytest.raises(ValueError):
            NativeAirPlayBackend(name="Test", audio_delay_ms=bad)
        with pytest.raises(ValueError):
            tuned.set_audio_delay_ms(bad)


def test_cli_audio_sync_and_delay_args():
    defaults = parse_args(["--dry-run"])
    assert defaults.audio_sync is True
    assert defaults.audio_delay == 0.0

    disabled = parse_args(["--dry-run", "--no-audio-sync"])
    assert disabled.audio_sync is False
    assert disabled.audio_delay == 0.0

    synced = parse_args(["--dry-run", "--audio-sync"])
    assert synced.audio_sync is True
    assert synced.audio_delay == 0.0

    neg_delay = parse_args(["--dry-run", "--audio-delay", "-150"])
    assert neg_delay.audio_sync is True
    assert neg_delay.audio_delay == pytest.approx(-150.0)

    frac_delay = parse_args(["--dry-run", "--audio-delay", "25.5"])
    assert frac_delay.audio_sync is True
    assert frac_delay.audio_delay == pytest.approx(25.5)

    with pytest.raises(SystemExit):
        parse_args(["--dry-run", "--no-audio-sync", "--audio-delay", "-50"])

    for bad in ("1500", "-1001", "nan", "inf"):
        with pytest.raises(SystemExit):
            parse_args(["--dry-run", "--audio-delay", bad])


def test_component_clamps_spectrum_bands_and_file_replay_has_no_audio(tmp_path):
    backend = FakeAirPlayBackend()
    component = AirPlayComponent(backend, EventBus())
    assert component.spectrum(8) is None  # not started
    component.start()
    assert component.spectrum(8) == ([0.0] * 8, [0.0] * 8)
    assert len(component.spectrum(0)[0]) == 1
    assert len(component.spectrum(10_000)[0]) == 256

    assert FileReplayBackend(tmp_path / "meta", tmp_path / "art").spectrum(8) is None
    assert NativeAirPlayBackend(name="Test").spectrum(8) is None
