from __future__ import annotations

import threading

from ..constants import SEEK_BACKWARD_JUMP, SEEK_BASE_MAX_AGE, SEEK_FORWARD_JUMP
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
        self._pending_jump: tuple[float, float, float] | None = None  # (pos, dur, at)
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
            self._pending_jump = None
            self.ever = False
            self.seek_seq = 0

    def _continues_seek_base(self, position: float, now: float) -> bool:
        """Does this reading continue the pre-jump timeline (a jitter blip)?"""
        if self._seek_base is None or self._seek_base_at <= 0.0:
            return False
        base_pos = self._seek_base[0]
        expected = base_pos + (now - self._seek_base_at)
        return base_pos - SEEK_BACKWARD_JUMP <= position <= expected + SEEK_FORWARD_JUMP

    def set(self, position: float, duration: float) -> None:
        with self._lock:
            now = self._clock.monotonic()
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
                elif jump and self._continues_seek_base(position, now):
                    blip = True
            if jump and not blip:
                if candidate is None:
                    self._seek_base = (self._position, self._duration)
                    self._seek_base_at = self._at
                self._pending_jump = (position, duration, now)
            self._last_raw_position = position
            self._position = position
            self._duration = duration
            self._at = now
            self.ever = True

    def seek_base(self, max_age: float) -> tuple[float, float] | None:
        with self._lock:
            if self._seek_base is None or (self._clock.monotonic() - self._seek_base_at) > max_age:
                return None
            return self._seek_base

    def stale(self, timeout: float) -> bool:
        with self._lock:
            return self.ever and (self._clock.monotonic() - self._at) > timeout

    def snapshot(
        self,
        max_age: float | None = None,
        min_at: float | None = None,
        raw: bool = False,
    ) -> tuple[float, float] | None:
        with self._lock:
            if self._duration <= 0:
                return None
            age = self._clock.monotonic() - self._at
            if max_age is not None and age > max_age:
                return None
            if min_at is not None and self._at < min_at:
                return None
            if raw:
                return self._position, self._duration
            position = min(self._position + max(0.0, min(age, 3.0)), self._duration)
            return position, self._duration
