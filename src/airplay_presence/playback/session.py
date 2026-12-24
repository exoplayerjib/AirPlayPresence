from __future__ import annotations

import threading

from .progress import ProgressTracker


class SessionStore:
    """Thread-safe snapshot facade for current playback and Discord presence state."""

    def __init__(self, progress: ProgressTracker) -> None:
        self._lock = threading.Lock()
        self._progress = progress
        self._meta: dict | None = None
        self._image: str | None = None
        self._paused = False
        self._status_line: str | None = None
        self._payload: dict | None = None
        # cleared | music | fallback:<reason>
        self._mode = "cleared"
        self._idle_since: float | None = None
        self._idle_payload: dict | None = None

    def set_payload(self, payload: dict | None) -> None:
        with self._lock:
            self._payload = dict(payload) if payload else None

    def payload(self) -> dict | None:
        with self._lock:
            return dict(self._payload) if self._payload else None

    def set_idle_payload(self, payload: dict | None) -> None:
        with self._lock:
            self._idle_payload = dict(payload) if payload else None

    def idle_payload(self) -> dict | None:
        with self._lock:
            return dict(self._idle_payload) if self._idle_payload else None

    def set_mode(self, mode: str, idle_since: float | None = None) -> None:
        with self._lock:
            self._mode = mode
            self._idle_since = idle_since

    def set_now_playing(self, meta: dict, image: str | None) -> None:
        with self._lock:
            self._meta = dict(meta)
            self._image = image
            self._paused = False

    def set_status_line(self, line: str | None) -> None:
        with self._lock:
            self._status_line = line

    def set_paused(self) -> None:
        with self._lock:
            self._paused = True

    def set_idle(self) -> None:
        with self._lock:
            self._meta = None
            self._image = None
            self._paused = False

    def snapshot(self) -> dict:
        with self._lock:
            meta = dict(self._meta) if self._meta else None
            image = self._image
            paused = self._paused
            status_line = self._status_line
            mode = self._mode
            idle_since = self._idle_since
        if not meta:
            return {
                "playing": False,
                "paused": False,
                "status_line": status_line,
                "mode": mode,
                "idle_since": idle_since,
            }
        progress = self._progress.snapshot()
        return {
            "playing": not paused,
            "paused": paused,
            "status_line": status_line,
            "mode": mode,
            "idle_since": idle_since,
            "title": meta.get("title"),
            "artist": meta.get("artist") or "",
            "album": meta.get("album") or "",
            "position": progress[0] if progress else None,
            "duration": progress[1] if progress else None,
            "image": image or "/art",
        }
