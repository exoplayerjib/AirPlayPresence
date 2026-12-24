from __future__ import annotations

import struct

from airplay_presence.airplay import AirPlayCallbacks, AirPlayComponent, FileReplayBackend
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
