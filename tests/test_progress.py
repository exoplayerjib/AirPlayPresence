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


def test_begin_track_does_not_take_the_first_print_for_a_seek():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.begin_track()
    tracker.set(20.0, 200.0)
    for position in (100.0, 101.0):  # one genuine seek
        clock.advance(1.0)
        tracker.set(position, 200.0)
    assert tracker.seek_seq == 1
    base = tracker.seek_base(SEEK_BASE_MAX_AGE)
    clock.advance(1.0)
    tracker.set(150.0, 200.0)  # still unconfirmed when the track changes

    tracker.begin_track()
    assert tracker.seek_seq == 1
    assert tracker.seek_base(SEEK_BASE_MAX_AGE) not in (None, base)
    for position in (0.0, 1.0, 2.0):
        clock.advance(1.0)
        tracker.set(position, 180.0)
    assert tracker.seek_seq == 1


def test_new_track_has_no_progress_until_a_print_of_its_own():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.begin_track()
    tracker.set(60.0, 200.0)
    clock.advance(1.0)
    tracker.begin_track()
    assert tracker.snapshot() is None

    tracker.set(61.0, 200.0)  # the old track, reported once more
    assert tracker.snapshot() is None
    clock.advance(PAUSE_TIMEOUT * 4)
    assert not tracker.stale(PAUSE_TIMEOUT)

    tracker.set(0.0, 180.0)
    assert tracker.snapshot(raw=True) == (0.0, 180.0)
    clock.advance(PAUSE_TIMEOUT + 0.1)
    assert tracker.stale(PAUSE_TIMEOUT)


def test_print_that_landed_before_the_metadata_counts_for_the_new_track():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    # nothing was playing before, so whatever was printed belongs to the first track
    tracker.set(42.0, 200.0)
    tracker.begin_track()
    assert tracker.snapshot(raw=True) == (42.0, 200.0)

    clock.advance(1.0)
    tracker.set(0.0, 180.0)
    tracker.begin_track()
    assert tracker.snapshot(raw=True) == (0.0, 180.0)

    # skipped too early in the track for the reset to look like a jump
    clock.advance(1.0)
    tracker.set(0.0, 210.0)
    tracker.begin_track()
    assert tracker.snapshot(raw=True) == (0.0, 210.0)
    clock.advance(1.0)
    tracker.set(1.0, 210.0)
    assert tracker.snapshot(raw=True) == (1.0, 210.0)
    assert tracker.seek_seq == 0

    # nor does it matter how long the previous track had been silent
    clock.advance(600.0)
    tracker.set(0.0, 190.0)
    tracker.begin_track()
    assert tracker.snapshot(raw=True) == (0.0, 190.0)

    # none of those resets says anything about a track that never reports progress
    clock.advance(0.5)
    tracker.begin_track()
    assert tracker.snapshot() is None


def test_song_after_radio_owns_the_print_that_preceded_its_metadata():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.begin_track()  # radio
    clock.advance(600.0)
    tracker.set(0.0, 180.0)
    tracker.begin_track()
    clock.advance(1.0)
    tracker.set(1.0, 180.0)
    assert tracker.snapshot(raw=True) == (1.0, 180.0)


def test_silent_track_is_stale_only_when_audio_is_known_to_be_stopped():
    clock = FakeClock()
    tracker = ProgressTracker(clock=clock)
    tracker.set(60.0, 200.0)
    clock.advance(30.0)
    tracker.begin_track()
    assert not tracker.stale(PAUSE_TIMEOUT, audio_stopped=True)
    clock.advance(PAUSE_TIMEOUT + 0.1)
    assert not tracker.stale(PAUSE_TIMEOUT)
    assert tracker.stale(PAUSE_TIMEOUT, audio_stopped=True)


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
