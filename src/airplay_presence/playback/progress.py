from __future__ import annotations

import threading

from ..constants import (
    PAUSE_TIMEOUT,
    SEEK_BACKWARD_JUMP,
    SEEK_BASE_MAX_AGE,
    SEEK_FORWARD_JUMP,
)
from ..core.clock import Clock, SystemClock


def new_track_signature(snap: tuple[float, float], prior: tuple[float, float] | None) -> bool:
    if prior is None:
        return True
    return snap[1] != prior[1] or snap[0] <= prior[0]


class ProgressTracker:
    """Thread-safe playback progress state with two-stage seek/jitter detection.

    A jump reading only arms a candidate (``_pending_jump``) and stores the
    pre-jump anchor (``_seek_base``); ``seek_seq`` only bumps when the next
    reading continues forward from the candidate. Oscillating counters (e.g.
    0 <-> 3s) return to the pre-jump timeline and are dropped as jitter.

    ``begin_track()`` separates one track's readings from the next one's. Until
    a reading matches the new track (``new_track_signature``), ``ever`` is False
    and ``snapshot()`` is empty: the old track may be reported once more, and
    live radio never reports anything.
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._lock = threading.Lock()
        self._position = 0.0
        self._duration = 0.0
        self._at = 0.0
        self._last_raw_position: float | None = None
        self._seek_base: tuple[float, float] | None = None
        self._seek_base_at = 0.0
        self._jumped_at = 0.0  # when a reading last left the timeline of _seek_base
        self._pending_jump: tuple[float, float, float] | None = None  # (pos, dur, at)
        self._track_at: float | None = None
        self._resumed_at = 0.0
        self._prior: tuple[float, float] | None = None  # what the previous track last read
        self.ever = False
        self.seek_seq = 0

    def reset(self) -> None:
        with self._lock:
            self._position = 0.0
            self._duration = 0.0
            self._at = 0.0
            self._last_raw_position = None
            self._seek_base = None
            self._seek_base_at = 0.0
            self._jumped_at = 0.0
            self._pending_jump = None
            self._track_at = None
            self._resumed_at = 0.0
            self._prior = None
            self.ever = False
            self.seek_seq = 0

    def begin_track(self) -> None:
        """Expect a new track, dropping the old one's jump state but not ``seek_base``.

        The position reset often lands before the metadata, so the latest
        reading may already be the new track's.
        """
        with self._lock:
            now = self._clock.monotonic()
            latest = (self._position, self._duration) if self._duration > 0 else None
            if self._track_at is None:
                prior = None  # nothing was playing: recent readings can only be this track's
            elif self._jumped_at > self._track_at and now - self._jumped_at <= SEEK_BASE_MAX_AGE:
                prior = self._seek_base
            else:
                prior = latest
            self._prior = prior
            self._track_at = now
            self._pending_jump = None
            self.ever = (
                latest is not None
                and latest != prior
                and now - self._at <= PAUSE_TIMEOUT
                and new_track_signature(latest, prior)
            )
            if not self.ever:
                self._last_raw_position = None

    def resume(self) -> None:
        """Audio is flowing again, so a reading is due however old the last one is."""
        with self._lock:
            self._resumed_at = self._clock.monotonic()

    def _continues_seek_base(self, position: float, now: float) -> bool:
        """Does this reading continue the pre-jump timeline (a jitter blip)?"""
        if self._seek_base is None or self._seek_base_at <= 0.0:
            return False
        base_pos = self._seek_base[0]
        expected = base_pos + (now - self._seek_base_at)
        return base_pos - SEEK_BACKWARD_JUMP <= position <= expected + SEEK_FORWARD_JUMP

    def _leave_timeline(
        self, base: tuple[float, float] | None, base_at: float, now: float
    ) -> None:
        self._seek_base = base
        self._seek_base_at = base_at
        self._jumped_at = now

    def set(self, position: float, duration: float) -> None:
        with self._lock:
            now = self._clock.monotonic()
            if not self.ever and new_track_signature((position, duration), self._prior):
                # The track's first reading: not a jump away from the old track's last
                self.ever = True
                self._last_raw_position = None
                self._pending_jump = None
                if self._track_at is not None and now - self._track_at > PAUSE_TIMEOUT:
                    # Silent until now (live radio), so likely the next track's already
                    self._leave_timeline(self._prior, self._track_at, now)
            prev = self._last_raw_position
            jump = prev is not None and (
                position > prev + SEEK_FORWARD_JUMP
                or position < prev - SEEK_BACKWARD_JUMP
            )
            candidate = self._pending_jump
            self._pending_jump = None
            blip = False
            if candidate is not None:
                cpos, cat = candidate[0], candidate[2]
                fresh = now - cat <= SEEK_BASE_MAX_AGE
                if fresh and not jump and cpos - 1.0 <= position <= cpos + (now - cat) + 1.0:
                    self.seek_seq += 1
                    self.ever = True
                elif jump and self._continues_seek_base(position, now):
                    blip = True
            if jump and not blip:
                if candidate is None:
                    self._leave_timeline((self._position, self._duration), self._at, now)
                self._pending_jump = (position, duration, now)
            elif candidate is None and prev is not None and abs(duration - self._duration) > 1.0:
                # The next track, started too early in this one to show as a jump
                self._leave_timeline((self._position, self._duration), self._at, now)
            self._last_raw_position = position
            self._position = position
            self._duration = duration
            self._at = now

    def seek_base(self, max_age: float) -> tuple[float, float] | None:
        with self._lock:
            if self._seek_base is None or (self._clock.monotonic() - self._jumped_at) > max_age:
                return None
            return self._seek_base

    def stale(self, timeout: float, audio_stopped: bool = False) -> bool:
        """Have the current track's readings gone silent for ``timeout``?

        A track without any reading is only stale when audio is known to be
        stopped (skipped to while paused); otherwise it may be live radio.
        """
        with self._lock:
            if self.ever:
                since = max(self._at, self._resumed_at)
            elif audio_stopped and self._track_at is not None:
                since = self._track_at
            else:
                return False
            return self._clock.monotonic() - since > timeout

    def snapshot(
        self,
        max_age: float | None = None,
        raw: bool = False,
    ) -> tuple[float, float] | None:
        with self._lock:
            if not self.ever or self._duration <= 0:
                return None
            age = self._clock.monotonic() - self._at
            if max_age is not None and age > max_age:
                return None
            if raw:
                return self._position, self._duration
            position = min(self._position + max(0.0, min(age, 3.0)), self._duration)
            return position, self._duration
