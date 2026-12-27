from __future__ import annotations

import logging
import os
import threading

from ..constants import SPECTRUM_MAX_BANDS
from ..core.bus import EventBus
from ..core.events import (
    ClientConnectionChanged,
    CoverArtReceived,
    PlaybackStateChanged,
    ProgressUpdated,
    TrackChanged,
)
from ..core.models import AirPlayStatus, TrackMetadata
from .backend import AirPlayCallbacks, FileReplayBackend
from .dmap import parse_dmap_metadata, parse_metadata_text

log = logging.getLogger("airplay-presence")


class _TuiStatusAdapter:
    """Lightweight status handle compatible with the existing TUI pills/cards."""

    def __init__(self, component: AirPlayComponent) -> None:
        self._component = component
        self.pid = os.getpid()
        self.returncode: int | None = None

    @property
    def is_embedded(self) -> bool:
        return self._component.mode == "native"

    @property
    def mode(self) -> str:
        return self._component.mode

    @property
    def port(self) -> int | None:
        return self._component.port

    def poll(self) -> int | None:
        if self._component.is_running:
            return None
        return self.returncode if self.returncode is not None else 1


class AirPlayComponent:
    """High-level AirPlay component translating backend callbacks to EventBus events."""

    def __init__(self, backend, bus: EventBus) -> None:
        self._backend = backend
        self._bus = bus
        self._lock = threading.Lock()
        self._client_name: str | None = None
        self._connected = False
        self._error: str | None = None
        self.dead_event = threading.Event()
        self._callbacks = AirPlayCallbacks(
            on_metadata=self._handle_metadata,
            on_cover_art=self._handle_cover_art,
            on_progress=self._handle_progress,
            on_playback_state=self._handle_playback_state,
            on_connection=self._handle_connection,
            on_log=self._handle_log,
        )
        if isinstance(self._backend, FileReplayBackend):
            self._backend.set_text_metadata_callback(self._handle_text_metadata)

    @property
    def mode(self) -> str:
        return self._backend.mode

    @property
    def is_running(self) -> bool:
        return bool(self._backend.is_running)

    @property
    def port(self) -> int | None:
        return self._backend.port

    def spectrum(self, bands: int) -> tuple[list[float], list[float]] | None:
        return self._backend.spectrum(max(1, min(SPECTRUM_MAX_BANDS, int(bands))))

    def start(self) -> None:
        self.dead_event.clear()
        with self._lock:
            self._error = None
        try:
            self._backend.start(self._callbacks)
        except Exception as exc:
            with self._lock:
                self._error = str(exc)
            self.dead_event.set()
            raise

    def stop(self) -> None:
        try:
            self._backend.stop()
        finally:
            self.dead_event.set()

    def status(self) -> AirPlayStatus:
        with self._lock:
            return AirPlayStatus(
                mode=self._backend.mode,
                running=self._backend.is_running,
                pid=os.getpid() if self._backend.mode == "native" else None,
                returncode=None if self._backend.is_running else 0,
                client_name=self._client_name,
                error=self._error,
                port=self._backend.port,
            )

    def tui_handle(self) -> tuple[_TuiStatusAdapter, threading.Event]:
        return (_TuiStatusAdapter(self), self.dead_event)

    # ------------------------------------------------------------ callbacks
    def _handle_metadata(self, raw_dmap: bytes) -> None:
        if not raw_dmap:
            self._bus.publish(TrackChanged(metadata=None))
            return
        meta = parse_dmap_metadata(raw_dmap)
        self._bus.publish(TrackChanged(metadata=meta if meta.has_track else None))

    def _handle_text_metadata(self, text: str) -> None:
        if not text:
            self._bus.publish(TrackChanged(metadata=None))
            return
        meta: TrackMetadata = parse_metadata_text(text)
        self._bus.publish(TrackChanged(metadata=meta if meta.has_track else None))

    def _handle_cover_art(self, raw_bytes: bytes) -> None:
        if raw_bytes:
            self._bus.publish(CoverArtReceived(data=bytes(raw_bytes)))

    def _handle_progress(self, position: float, duration: float) -> None:
        if duration > 0:
            self._bus.publish(ProgressUpdated(position=float(position), duration=float(duration)))

    def _handle_playback_state(self, state: str) -> None:
        self._bus.publish(PlaybackStateChanged(state=state))

    def _handle_connection(self, connected: bool, client_name: str) -> None:
        with self._lock:
            self._connected = bool(connected)
            self._client_name = client_name or None
        self._bus.publish(ClientConnectionChanged(connected=connected, client_name=client_name))

    @staticmethod
    def _handle_log(level: int, message: str) -> None:
        # Map libairplay syslog levels (0=emerg .. 7=debug) to Python logging
        if level <= 3:
            log.error("airplay: %s", message)
        elif level == 4:
            log.warning("airplay: %s", message)
        elif level <= 6:
            log.info("airplay: %s", message)
        else:
            log.debug("airplay: %s", message)
