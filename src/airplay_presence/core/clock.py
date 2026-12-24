from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """Injectable clock interface for deterministic timing and unit tests."""

    def monotonic(self) -> float: ...

    def time(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Production clock delegating to the standard library ``time`` module."""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
