from __future__ import annotations

from airplay_presence.constants import PAUSE_TIMEOUT, SEEK_BASE_MAX_AGE
from airplay_presence.playback.progress import ProgressTracker, new_track_signature
from airplay_presence.playback.session import SessionStore
from tests.fakes import FakeClock


def test_normal_progress_and_interpolation_cap():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(10.0, 100.0)
    assert tracker.snapshot(raw=True) == (10.0, 100.0)

    clock.advance(2.0)
    assert tracker.snapshot() == (12.0, 100.0)

    # Interpolation caps at +3s
    clock.advance(5.0)
    assert tracker.snapshot() == (13.0, 100.0)

    # Clamped at duration
    tracker.set(99.0, 100.0)
    clock.advance(3.0)
    assert tracker.snapshot() == (100.0, 100.0)


def test_genuine_forward_and_backward_seek_confirm_on_next_print():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(10.0, 200.0)
    clock.advance(1.0)
    tracker.set(11.0, 200.0)
    assert tracker.seek_seq == 0

    # Forward jump arms candidate, does not bump yet
    clock.advance(1.0)
    tracker.set(60.0, 200.0)
    assert tracker.seek_seq == 0
    assert tracker.seek_base(SEEK_BASE_MAX_AGE) == (11.0, 200.0)

    # Next print continues forward from 60 -> confirmed!
    clock.advance(1.0)
    tracker.set(61.0, 200.0)
    assert tracker.seek_seq == 1

    # Backward jump to 20 -> armed, then confirmed at 21
    clock.advance(1.0)
    tracker.set(20.0, 200.0)
    assert tracker.seek_seq == 1
    clock.advance(1.0)
    tracker.set(21.0, 200.0)
    assert tracker.seek_seq == 2


def test_oscillating_jitter_produces_no_seek_bumps():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(0.0, 200.0)
    # Oscillate 0 <-> 3s repeatedly (the "green 0:03 that never moves" bug)
    for _ in range(10):
        clock.advance(1.0)
        tracker.set(3.0, 200.0)
        clock.advance(1.0)
        tracker.set(0.0, 200.0)
    assert tracker.seek_seq == 0


def test_chained_jump_keeps_initial_seek_base_and_expires():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(20.0, 200.0)
    clock.advance(1.0)
    tracker.set(50.0, 200.0)
    clock.advance(1.0)
    tracker.set(80.0, 200.0)
    assert tracker.seek_base(SEEK_BASE_MAX_AGE) == (20.0, 200.0)
    assert tracker.seek_seq == 0

    clock.advance(SEEK_BASE_MAX_AGE + 1.0)
    assert tracker.seek_base(SEEK_BASE_MAX_AGE) is None
    tracker.set(81.0, 200.0)
    assert tracker.seek_seq == 0  # expired candidate ignored


def test_stale_and_new_track_signature():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    assert not tracker.stale(PAUSE_TIMEOUT)
    tracker.set(5.0, 120.0)
    clock.advance(PAUSE_TIMEOUT + 0.1)
    assert tracker.stale(PAUSE_TIMEOUT)

    assert new_track_signature((1.0, 120.0), None) is True
    assert new_track_signature((5.0, 180.0), (4.0, 120.0)) is True  # duration changed
    assert new_track_signature((1.0, 120.0), (10.0, 120.0)) is True  # pos reset
    assert new_track_signature((12.0, 120.0), (10.0, 120.0)) is False


def test_session_store_snapshot():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(15.0, 180.0)
    store = SessionStore(tracker)

    assert store.snapshot()["playing"] is False
    store.set_now_playing({"title": "Echo", "artist": "Artist", "album": "Album"}, None)
    store.set_mode("music")
    store.set_status_line("state")
    snap = store.snapshot()
    assert snap["playing"] is True
    assert snap["title"] == "Echo"
    assert snap["image"] == "/art"
    assert snap["position"] == 15.0
    assert snap["duration"] == 180.0

    store.set_paused()
    assert store.snapshot()["paused"] is True
    store.set_idle()
    assert store.snapshot()["playing"] is False
