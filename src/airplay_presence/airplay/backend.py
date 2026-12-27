from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..constants import AUDIO_DELAY_MAX_MS
from .dmap import parse_metadata_text

log = logging.getLogger("airplay-presence")


def _validate_audio_delay_ms(delay_ms: float) -> float:
    value = float(delay_ms)
    if not math.isfinite(value) or abs(value) > AUDIO_DELAY_MAX_MS:
        raise ValueError(
            f"audio_delay_ms must be between -{AUDIO_DELAY_MAX_MS:g} and {AUDIO_DELAY_MAX_MS:g}"
        )
    return value


@dataclass
class AirPlayCallbacks:
    on_metadata: Callable[[bytes], None] | None = None
    on_cover_art: Callable[[bytes], None] | None = None
    on_progress: Callable[[float, float], None] | None = None
    on_playback_state: Callable[[str], None] | None = None
    on_connection: Callable[[bool, str], None] | None = None
    on_log: Callable[[int, str], None] | None = None


class NativeAirPlayBackend:
    """In-process AirPlay receiver backed by ``airplay_presence._airplay``."""

    def __init__(
        self,
        name: str = "AirPlayPresence",
        port: int | None = None,
        hw_addr: bytes | None = None,
        audio_device: str = "autoaudiosink",
        keyfile: str = "",
        nohold: bool = True,
        audio_sync: bool = True,
        audio_delay_ms: float = 0.0,
    ) -> None:
        self._name = name
        self._requested_port = port
        self._hw_addr = hw_addr
        self._audio_device = audio_device
        self._keyfile = keyfile
        self._nohold = nohold
        self._audio_sync = bool(audio_sync)
        self._audio_delay_ms = _validate_audio_delay_ms(audio_delay_ms)
        self._server = None

    @property
    def mode(self) -> str:
        return "native"

    @property
    def is_running(self) -> bool:
        return bool(self._server is not None and self._server.is_running)

    @property
    def port(self) -> int | None:
        if self._server is None:
            return None
        p = int(self._server.port)
        return p if p > 0 else None

    @property
    def audio_sync(self) -> bool:
        return self._audio_sync

    @property
    def audio_delay_ms(self) -> float:
        return self._audio_delay_ms

    def set_audio_delay_ms(self, delay_ms: float) -> None:
        self._audio_delay_ms = _validate_audio_delay_ms(delay_ms)
        if self._server is not None:
            self._server.set_audio_delay_ms(self._audio_delay_ms)

    def spectrum(self, bands: int) -> tuple[list[float], list[float]] | None:
        """(left, right) band magnitudes of the audio sounding now, if any."""
        if self._server is None:
            return None
        from .._airplay import spectrum

        return spectrum(bands)

    def start(self, callbacks: AirPlayCallbacks) -> None:
        from .._airplay import NativeAirPlayServer

        server = NativeAirPlayServer(
            name=self._name,
            port=self._requested_port,
            hw_addr=self._hw_addr,
            audio_device=self._audio_device,
            keyfile=self._keyfile,
            nohold=self._nohold,
            audio_sync=self._audio_sync,
            audio_delay_ms=self._audio_delay_ms,
        )
        server.set_callbacks(
            on_metadata=callbacks.on_metadata,
            on_cover_art=callbacks.on_cover_art,
            on_progress=callbacks.on_progress,
            on_playback_state=callbacks.on_playback_state,
            on_connection=callbacks.on_connection,
            on_log=callbacks.on_log,
        )
        server.start()
        self._server = server

    def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.stop()


class FileReplayBackend:
    """File-polling fallback backend for ``--no-uxplay`` offline/external runs.

    Watches ``meta_path`` and ``image_path`` written by an external uxplay
    process (or test harness) and emits the same callbacks as the native
    in-process receiver.
    """

    def __init__(
        self,
        meta_path: Path,
        image_path: Path,
        poll_interval: float = 0.25,
    ) -> None:
        self.meta_path = meta_path
        self.image_path = image_path
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._last_meta_stamp: tuple[int, int] | None = None
        self._last_meta_existed = False
        self._last_image_stamp: tuple[int, int] | None = None
        self._on_text_metadata: Callable[[str], None] | None = None

    @property
    def mode(self) -> str:
        return "file"

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def port(self) -> int | None:
        return None

    def spectrum(self, bands: int) -> None:
        """Replayed files carry no audio."""
        return None

    def set_text_metadata_callback(self, callback: Callable[[str], None] | None) -> None:
        self._on_text_metadata = callback

    def start(self, callbacks: AirPlayCallbacks) -> None:
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._poll_loop,
            args=(callbacks,),
            name="airplay-file-replay",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def poll_once(self, callbacks: AirPlayCallbacks) -> None:
        meta_stamp = self._stamp(self.meta_path)
        if meta_stamp is None:
            if self._last_meta_existed:
                self._last_meta_existed = False
                self._last_meta_stamp = None
                if self._on_text_metadata is not None:
                    self._on_text_metadata("")
                elif callbacks.on_metadata is not None:
                    callbacks.on_metadata(b"")
        elif meta_stamp != self._last_meta_stamp:
            self._last_meta_existed = True
            self._last_meta_stamp = meta_stamp
            try:
                text = self.meta_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if self._on_text_metadata is not None:
                self._on_text_metadata(text)
            elif callbacks.on_metadata is not None:
                # Re-encode minimal mlit so generic callers still work
                meta = parse_metadata_text(text)
                if not meta.has_track:
                    callbacks.on_metadata(b"")

        image_stamp = self._stamp(self.image_path)
        if image_stamp is not None and image_stamp != self._last_image_stamp:
            self._last_image_stamp = image_stamp
            try:
                data = self.image_path.read_bytes()
            except OSError:
                data = b""
            if data and callbacks.on_cover_art is not None:
                callbacks.on_cover_art(data)

    def _poll_loop(self, callbacks: AirPlayCallbacks) -> None:
        # Emit initial state immediately
        self.poll_once(callbacks)
        while not self._stop.wait(self.poll_interval):
            try:
                self.poll_once(callbacks)
            except Exception:
                log.exception("file replay poll failed")
