from __future__ import annotations

import threading
from typing import Any


class FakeClock:
    """Deterministic manual clock for unit tests."""

    def __init__(self, start_monotonic: float = 100.0, start_time: float = 1_700_000_000.0) -> None:
        self._lock = threading.Lock()
        self._mono = start_monotonic
        self._wall = start_time
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self._mono

    def time(self) -> float:
        with self._lock:
            return self._wall

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)
        with self._lock:
            self.sleeps.append(seconds)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._mono += seconds
            self._wall += seconds


def make_jpeg(payload_size: int = 2500) -> bytes:
    """Generate minimal valid JPEG bytes exceeding MIN_ART_BYTES."""
    body = b"\x00" * payload_size
    return b"\xff\xd8\xff\xe0" + body + b"\xff\xd9"


class FakeTunnel:
    def __init__(
        self,
        url: str | None = "https://demo.trycloudflare.com",
        enabled: bool = True,
        ready: bool | None = None,
        generation: int = 1,
        port: int = 8081,
    ) -> None:
        self.enabled = enabled
        self.url = url
        self.generation = generation
        self.port = port
        self._ready = (url is not None and enabled) if ready is None else ready
        self._status = "ready" if self._ready else ("disabled" if not enabled else "starting")
        self._on_ready = None

    @property
    def status(self) -> str:
        return self._status

    @property
    def ready(self) -> bool:
        return self._ready and self.url is not None

    def set_url(self, url: str | None, ready: bool | None = None, status: str | None = None) -> None:
        if url != self.url:
            self.generation += 1
        self.url = url
        self._ready = (url is not None) if ready is None else ready
        self._status = status or ("ready" if self._ready else "starting")
        if self._ready and self._on_ready:
            self._on_ready()

    def set_on_ready(self, callback) -> None:
        self._on_ready = callback

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "status": self._status,
            "url": self.url,
            "generation": self.generation,
            "ready": self.ready,
            "port": self.port,
        }

    def start(self) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def mark_unavailable(self, status: str) -> None:
        self._status = status
        self.url = None
        self._ready = False
        self.generation += 1


class FakeTransport:
    """In-memory pypresence transport for PresenceService tests."""

    def __init__(self, connect_errors: list[Exception] | None = None, update_errors: list[Exception] | None = None) -> None:
        self.connected = False
        self.closed = False
        self.calls: list[tuple[str, dict | None]] = []
        self._connect_errors = list(connect_errors or [])
        self._update_errors = list(update_errors or [])

    def connect(self) -> None:
        if self._connect_errors:
            raise self._connect_errors.pop(0)
        self.connected = True

    def update(self, **payload: Any) -> None:
        if self._update_errors:
            raise self._update_errors.pop(0)
        self.calls.append(("update", dict(payload)))

    def clear(self) -> None:
        self.calls.append(("clear", None))

    def close(self) -> None:
        self.closed = True
        self.connected = False


class FakeAirPlayBackend:
    def __init__(self, mode: str = "native", port: int | None = 7000) -> None:
        self._mode = mode
        self._port = port
        self._running = False
        self.callbacks = None
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def port(self) -> int | None:
        return self._port

    def spectrum(self, bands: int) -> tuple[list[float], list[float]] | None:
        return ([0.0] * bands, [0.0] * bands) if self._running else None

    def start(self, callbacks: Any) -> None:
        self.callbacks = callbacks
        self._running = True
        self.start_calls += 1

    def stop(self) -> None:
        self._running = False
        self.stop_calls += 1
