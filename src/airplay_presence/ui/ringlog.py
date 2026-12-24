"""In-memory log ring buffer shared by the terminal UI.

Every record is kept twice: as the fully formatted line (the classic plain
log shape, used by the fallback stderr path) and as structured fields the
TUI uses for level filters, search, and the unread WARN/ERROR badge. The
buffer stays bounded; `since()` lets the UI pull only what it has not seen
yet, and cumulative level totals survive trimming so a burst of errors
queued far back still shows up in the badge.
"""

from __future__ import annotations

import collections
import logging
import threading

from ..constants import RING_CAPACITY


class LogLine:
    __slots__ = ("formatted", "seq", "levelno", "levelname", "message", "created")

    def __init__(
        self,
        formatted: str,
        seq: int,
        levelno: int = 0,
        levelname: str = "",
        message: str = "",
        created: float = 0.0,
    ):
        self.formatted = formatted
        self.seq = seq
        self.levelno = levelno
        self.levelname = levelname
        self.message = message
        self.created = created

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"LogLine(seq={self.seq}, {self.formatted!r})"


class RingBufferHandler(logging.Handler):
    """Append formatted records to a bounded deque; wake the UI for each line."""

    def __init__(self, capacity: int = RING_CAPACITY, level: int = logging.INFO):
        super().__init__(level=level)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
        self._lines: collections.deque[LogLine] = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._seq = 0
        self._trouble = 0  # cumulative WARNING+ records, trimming-proof
        self._wake = threading.Event()

    @property
    def wake(self) -> threading.Event:
        return self._wake

    @property
    def capacity(self) -> int:
        return self._lines.maxlen or 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
        except Exception:
            return
        try:
            message = record.getMessage()
        except Exception:
            message = record.msg if isinstance(record.msg, str) else str(record.msg)
        with self._lock:
            self._seq += 1
            if record.levelno >= logging.WARNING:
                self._trouble += 1
            self._lines.append(
                LogLine(
                    text,
                    self._seq,
                    levelno=record.levelno,
                    levelname=record.levelname,
                    message=message,
                    created=record.created,
                )
            )
        self._wake.set()

    def snapshot(self) -> list[LogLine]:
        with self._lock:
            return list(self._lines)

    def since(self, seq: int) -> list[LogLine]:
        """Return only the lines the caller has not seen yet (seq is exclusive)."""
        with self._lock:
            if seq >= self._seq:
                return []  # steady-state polling (4x/s) stays O(1)
            return [line for line in self._lines if line.seq > seq]

    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def trouble_total(self) -> int:
        """Cumulative count of WARNING/ERROR/CRITICAL lines (never decreases)."""
        with self._lock:
            return self._trouble

    def clear(self) -> None:
        """Drop buffered lines (the --log file keeps the full history)."""
        with self._lock:
            self._lines.clear()
        self._wake.set()
