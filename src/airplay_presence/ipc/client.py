"""Client and UiContext proxy adapters for attaching the TUI to a running daemon."""

from __future__ import annotations

import collections
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any

from ..constants import SPECTRUM_FEED_FPS
from ..ui.ringlog import LogLine
from .protocol import (
    DEFAULT_CONTROL_SOCKET,
    DaemonUnavailableError,
    RpcError,
    recv_message,
    send_message,
)

log = logging.getLogger("airplay-presence")


class ControlClient:
    """Thread-safe persistent AF_UNIX JSON-RPC client."""

    def __init__(
        self,
        socket_path: str | Path = DEFAULT_CONTROL_SOCKET,
        timeout: float = 3.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 0

    def _connect_locked(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(str(self.socket_path))
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            raise DaemonUnavailableError(f"cannot connect to {self.socket_path}: {exc}") from exc
        self._sock = sock
        self._buf = bytearray()
        return sock

    def _close_locked(self) -> None:
        sock = self._sock
        self._sock = None
        self._buf = bytearray()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        retry: bool = False,
    ) -> dict[str, Any]:
        payload = {"method": method, "params": params or {}}
        with self._lock:
            attempts = 2 if retry else 1
            last_err: DaemonUnavailableError | None = None
            for attempt in range(attempts):
                self._next_id += 1
                req_id = self._next_id
                payload["id"] = req_id
                try:
                    sock = self._connect_locked()
                    send_message(sock, payload)
                    resp, self._buf = recv_message(sock, self._buf)
                except (OSError, DaemonUnavailableError) as exc:
                    self._close_locked()
                    last_err = (
                        exc
                        if isinstance(exc, DaemonUnavailableError)
                        else DaemonUnavailableError(str(exc))
                    )
                    if attempt + 1 < attempts:
                        continue
                    raise last_err from exc

                if not resp.get("ok"):
                    message = str(resp.get("error") or "RPC error")
                    error_type = resp.get("error_type")
                    if error_type == "ValueError":
                        raise ValueError(message)
                    raise RpcError(message, error_type=error_type)
                result = resp.get("result")
                return result if isinstance(result, dict) else {"value": result}
            assert last_err is not None
            raise last_err

    def wait_ready(self, timeout: float = 15.0, interval: float = 0.1) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                self.call("ping")
                return True
            except (DaemonUnavailableError, RpcError):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(interval)

    def wait_closed(self, timeout: float = 5.0, interval: float = 0.1) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                snap = self.call("snapshot", {"log_since": 0})
                if not snap.get("running", True):
                    return True
            except (DaemonUnavailableError, RpcError):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)


class _RemoteSessionStore:
    def __init__(self) -> None:
        self._state: dict[str, Any] = {}
        self._payload: dict[str, Any] | None = None
        self._idle_payload: dict[str, Any] | None = None

    def update(
        self,
        state: dict[str, Any],
        payload: dict[str, Any] | None,
        idle_payload: dict[str, Any] | None,
    ) -> None:
        self._state = dict(state)
        self._payload = dict(payload) if payload else None
        self._idle_payload = dict(idle_payload) if idle_payload else None

    def snapshot(self) -> dict[str, Any]:
        return dict(self._state)

    def payload(self) -> dict[str, Any] | None:
        return dict(self._payload) if self._payload else None

    def idle_payload(self) -> dict[str, Any] | None:
        return dict(self._idle_payload) if self._idle_payload else None


class _RemoteRingBuffer:
    def __init__(self, client: ControlClient, capacity: int = 2000) -> None:
        self._client = client
        self._capacity = max(1, int(capacity))
        self._lines: collections.deque[LogLine] = collections.deque(maxlen=self._capacity)
        self._lock = threading.Lock()
        self._last_seq = 0
        self._trouble = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    def update(self, data: dict[str, Any]) -> None:
        cap = max(1, int(data.get("capacity") or self._capacity))
        lines_raw = data.get("lines") or []
        last_seq = int(data.get("last_seq") or 0)
        trouble = int(data.get("trouble_total") or 0)
        with self._lock:
            if cap != self._capacity:
                self._capacity = cap
                self._lines = collections.deque(self._lines, maxlen=cap)
            if last_seq < self._last_seq:
                self._lines.clear()
            for item in lines_raw:
                formatted, seq, levelno, levelname, message, created = item
                if seq > self._last_seq:
                    self._lines.append(
                        LogLine(
                            formatted,
                            int(seq),
                            levelno=int(levelno),
                            levelname=str(levelname),
                            message=str(message),
                            created=float(created),
                        )
                    )
            self._last_seq = last_seq
            self._trouble = trouble

    def snapshot(self) -> list[LogLine]:
        with self._lock:
            return list(self._lines)

    def since(self, seq: int) -> list[LogLine]:
        with self._lock:
            if seq >= self._last_seq:
                return []
            return [line for line in self._lines if line.seq > seq]

    def last_seq(self) -> int:
        with self._lock:
            return self._last_seq

    def trouble_total(self) -> int:
        with self._lock:
            return self._trouble

    def clear(self) -> None:
        try:
            res = self._client.call("ring_clear")
            with self._lock:
                self._lines.clear()
                self._last_seq = int(res.get("last_seq") or self._last_seq)
                self._trouble = int(res.get("trouble_total") or self._trouble)
        except (DaemonUnavailableError, RpcError):
            with self._lock:
                self._lines.clear()


class _RemoteBridge:
    def __init__(self) -> None:
        self.status = "connecting"
        self.connected = False
        self.activated = False
        self.gate_required = False
        self.ipc_open = False
        self.activation_reason: str | None = None
        self.last_send_age: float | None = None

    def update(self, data: dict[str, Any]) -> None:
        self.status = str(data.get("status") or "connecting")
        self.connected = bool(data.get("connected"))
        self.activated = bool(data.get("activated"))
        self.gate_required = bool(data.get("gate_required"))
        self.ipc_open = bool(data.get("ipc_open"))
        self.activation_reason = data.get("activation_reason")
        age = data.get("last_send_age")
        self.last_send_age = float(age) if age is not None else None


class _RemoteTunnel:
    def __init__(self) -> None:
        self._snap: dict[str, Any] = {
            "enabled": False,
            "ready": False,
            "status": "disabled",
            "url": None,
            "generation": 0,
        }

    def update(self, data: dict[str, Any]) -> None:
        self._snap = dict(data)

    def snapshot(self) -> dict[str, Any]:
        return dict(self._snap)

    @property
    def ready(self) -> bool:
        return bool(self._snap.get("ready"))


class _RemoteArtwork:
    def __init__(self, client: ControlClient) -> None:
        self._client = client
        self.itunes = False
        self.deezer: object | None = None
        self.last_failure_kind: str | None = None
        self._cached_entries: list[dict[str, Any]] = []

    def update(self, data: dict[str, Any]) -> None:
        self.itunes = bool(data.get("itunes"))
        self.deezer = object() if data.get("has_deezer") else None
        self.last_failure_kind = data.get("last_failure_kind")

    def cache_entries(self) -> list[dict[str, Any]]:
        try:
            res = self._client.call("cache_entries", retry=True)
            entries = res.get("entries")
            if isinstance(entries, list):
                self._cached_entries = entries
        except (DaemonUnavailableError, RpcError):
            pass
        return list(self._cached_entries)


class _RemoteLocalArt:
    def __init__(self) -> None:
        self._info: dict[str, Any] = {
            "exists": False,
            "size": 0,
            "valid": False,
            "empty": True,
            "age": 0.0,
            "source": "memory",
        }

    def update(self, data: dict[str, Any]) -> None:
        self._info = dict(data)

    def cover_info(self) -> dict[str, Any]:
        return dict(self._info)


class _RemoteWebUI:
    def __init__(self, client: ControlClient) -> None:
        self._client = client
        self.enabled = False
        self.running = False
        self.port = 8080
        self.url = "http://127.0.0.1:8080"
        self.last_error: str | None = None
        self.browser_allowed = False

    def update(self, data: dict[str, Any]) -> None:
        self.enabled = bool(data.get("enabled"))
        self.running = bool(data.get("running"))
        self.port = int(data.get("port") or self.port)
        self.url = str(data.get("url") or self.url)
        self.last_error = data.get("last_error")
        self.browser_allowed = bool(data.get("browser_allowed"))

    def launch(self) -> str | None:
        res = self._client.call("webui_launch")
        self.running = bool(res.get("running"))
        self.last_error = res.get("last_error")
        return res.get("url")

    def open_browser(self) -> bool:
        res = self._client.call("webui_open_browser")
        return bool(res.get("opened"))

    def stop(self) -> None:
        res = self._client.call("webui_stop")
        self.running = bool(res.get("running"))


class _RemoteMpris:
    def __init__(self) -> None:
        self.is_connected = False

    def update(self, data: dict[str, Any]) -> None:
        self.is_connected = bool(data.get("is_connected"))


class _RemoteAirPlayHandle:
    def __init__(self) -> None:
        self.pid: int | None = None
        self.is_embedded = True
        self.returncode: int | None = None

    def update(self, data: dict[str, Any]) -> None:
        self.pid = data.get("pid")
        self.is_embedded = bool(data.get("is_embedded"))
        self.returncode = data.get("returncode")

    def poll(self) -> int | None:
        return self.returncode


class _RemotePresenceConfig:
    def __init__(self, client: ControlClient, path: Path) -> None:
        self._client = client
        self.path = path
        self._data: dict[str, Any] = {}
        self.revision = 0

    def update(self, data: dict[str, Any], revision: int, path: Path | None = None) -> None:
        self._data = dict(data)
        self.revision = int(revision)
        if path is not None:
            self.path = path

    def get(self) -> dict[str, Any]:
        return dict(self._data)

    def set(self, mapping: dict[str, Any]) -> dict[str, Any]:
        res = self._client.call("config_set", {"mapping": mapping})
        saved = res.get("saved") or {}
        self._data = dict(saved)
        self.revision = int(res.get("revision", self.revision))
        return dict(saved)

    def set_buttons(self, mapping: dict[str, Any]) -> dict[str, Any]:
        res = self._client.call("config_set_buttons", {"mapping": mapping})
        saved = res.get("saved") or {}
        self._data = dict(saved)
        self.revision = int(res.get("revision", self.revision))
        return dict(saved)


class _RemoteIdleConfig:
    def __init__(self, client: ControlClient, path: Path) -> None:
        self._client = client
        self.path = path
        self._data: dict[str, Any] = {}
        self.revision = 0

    def update(self, data: dict[str, Any], revision: int, path: Path | None = None) -> None:
        self._data = dict(data)
        self.revision = int(revision)
        if path is not None:
            self.path = path

    def get(self) -> dict[str, Any]:
        return dict(self._data)

    def set(self, mapping: dict[str, Any]) -> dict[str, Any]:
        res = self._client.call("idle_config_set", {"mapping": mapping})
        saved = res.get("saved") or {}
        self._data = dict(saved)
        self.revision = int(res.get("revision", self.revision))
        return dict(saved)

    def reload_if_changed(self) -> bool:
        try:
            res = self._client.call("idle_config_reload", retry=True)
        except (DaemonUnavailableError, RpcError):
            return False
        data = res.get("data")
        if isinstance(data, dict):
            self._data = dict(data)
        self.revision = int(res.get("revision", self.revision))
        return bool(res.get("changed"))


class _RemoteSpectrum:
    """Streams visualizer frames over a connection of its own.

    The UI thread only ever picks up the newest frame: a busy daemon makes the
    bars stutter instead of freezing the terminal, and frames never queue behind
    (or in front of) the snapshot/control calls on the main connection.
    """

    IDLE_AFTER = 1.0

    def __init__(self, socket_path: Path) -> None:
        self._client = ControlClient(socket_path, timeout=1.0)
        self._wanted = threading.Event()
        self._closed = False
        self._thread: threading.Thread | None = None
        self._bands = 0
        self._asked_at = 0.0
        self._levels: tuple[list[float], list[float]] | None = None

    def __call__(self, bands: int) -> tuple[list[float], list[float]] | None:
        if self._closed:
            return None
        self._bands = int(bands)
        self._asked_at = time.monotonic()
        self._wanted.set()
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="spectrum-feed", daemon=True
            )
            self._thread.start()
        return self._levels

    def close(self) -> None:
        self._closed = True
        self._wanted.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._client.close()

    def _run(self) -> None:
        due = 0.0
        while True:
            self._wanted.wait()
            if self._closed:
                return
            now = time.monotonic()
            if now - self._asked_at > self.IDLE_AFTER:
                self._levels = None
                self._wanted.clear()
                continue
            try:
                levels = self._client.call("spectrum", {"bands": self._bands}).get("levels")
            except (DaemonUnavailableError, RpcError, ValueError) as exc:
                # The main connection notices a stopped daemon; nothing to add here.
                log.debug("visualizer feed stopped: %s", exc)
                self._levels = None
                self._closed = True
                return
            self._levels = (levels[0], levels[1]) if levels else None
            # a fixed schedule: sleeping "the rest of the frame" drifts by every
            # late wake-up; after a stall it starts over instead of catching up
            due = max(due + 1.0 / SPECTRUM_FEED_FPS, time.monotonic())
            time.sleep(max(0.0, due - time.monotonic()))


class RemoteUiSession:
    """Maintains remote proxy objects synced against a daemon ControlServer."""

    def __init__(self, client: ControlClient) -> None:
        self.client = client
        self.stop_event = threading.Event()
        self.daemon_stopped = False
        self.shutdown_sent = False

        self.state = _RemoteSessionStore()
        self.ring = _RemoteRingBuffer(client)
        self.bridge = _RemoteBridge()
        self.tunnel = _RemoteTunnel()
        self.artwork = _RemoteArtwork(client)
        self.local_art = _RemoteLocalArt()
        self.webui = _RemoteWebUI(client)
        self.mpris = _RemoteMpris()
        self.airplay_handle = _RemoteAirPlayHandle()
        self.spectrum = _RemoteSpectrum(client.socket_path)
        self.config = _RemotePresenceConfig(client, Path("config.json"))
        self.idle_config = _RemoteIdleConfig(client, Path("idle-presence.conf"))

        self._has_mpris = False
        self._has_uxplay = False
        self._has_local_art = False
        self._dry_run = False
        self._verbose = False
        self._config_path = Path("config.json")
        self._cover_path = Path("/tmp/uxplay/image.jpeg")

    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        self._dry_run = bool(snap.get("dry_run"))
        self._verbose = bool(snap.get("verbose"))
        self._config_path = Path(str(snap.get("config_path") or "config.json"))
        self._cover_path = Path(str(snap.get("cover_path") or "/tmp/uxplay/image.jpeg"))
        idle_path = Path(str(snap.get("idle_config_path") or "idle-presence.conf"))

        self.state.update(
            snap.get("state") or {},
            snap.get("payload"),
            snap.get("idle_payload"),
        )
        self.bridge.update(snap.get("bridge") or {})
        self.tunnel.update(snap.get("tunnel") or {})
        self.artwork.update(snap.get("artwork") or {})
        self.webui.update(snap.get("webui") or {})

        mpris_data = snap.get("mpris")
        if mpris_data is None:
            self._has_mpris = False
        else:
            self._has_mpris = True
            self.mpris.update(mpris_data)

        uxplay_data = snap.get("uxplay")
        if uxplay_data is None:
            self._has_uxplay = False
        else:
            self._has_uxplay = True
            self.airplay_handle.update(uxplay_data)

        local_art_data = snap.get("local_art")
        if local_art_data is None:
            self._has_local_art = False
        else:
            self._has_local_art = True
            self.local_art.update(local_art_data)

        cfg = snap.get("config") or {}
        self.config.update(
            cfg.get("data") or {},
            int(cfg.get("revision") or 0),
            path=self._config_path,
        )
        idle_cfg = snap.get("idle_config") or {}
        self.idle_config.update(
            idle_cfg.get("data") or {},
            int(idle_cfg.get("revision") or 0),
            path=idle_path,
        )
        self.ring.update(snap.get("ring") or {})

        if not snap.get("running", True):
            self.daemon_stopped = True
            self.stop_event.set()

    def connect(self) -> None:
        snap = self.client.call("snapshot", {"log_since": 0}, retry=True)
        self._apply_snapshot(snap)

    def poll(self) -> None:
        try:
            snap = self.client.call("snapshot", {"log_since": self.ring.last_seq()}, retry=True)
        except (DaemonUnavailableError, RpcError):
            self.daemon_stopped = True
            self.stop_event.set()
            return
        self._apply_snapshot(snap)

    def close(self) -> None:
        self.spectrum.close()

    def activate_discord(self, reason: str) -> bool:
        try:
            res = self.client.call("activate_discord", {"reason": reason})
            return bool(res.get("activated"))
        except (DaemonUnavailableError, RpcError):
            self.daemon_stopped = True
            self.stop_event.set()
            return False

    def request_shutdown(self) -> None:
        if self.shutdown_sent:
            return
        self.shutdown_sent = True
        try:
            self.client.call("shutdown")
        except (DaemonUnavailableError, RpcError):
            self.daemon_stopped = True

    def build_ui_context(self):
        from ..ui.tui import UiContext

        return UiContext(
            state=self.state,
            ring=self.ring,
            bridge=self.bridge,
            tunnel=self.tunnel,
            artwork=self.artwork,
            webui=self.webui,
            mpris=self.mpris if self._has_mpris else None,
            uxplay=(self.airplay_handle, self.stop_event) if self._has_uxplay else None,
            spectrum=self.spectrum if self._has_uxplay else None,
            local_art=self.local_art if self._has_local_art else None,
            config_path=self._config_path,
            cover_path=self._cover_path,
            config=self.config,
            idle_config=self.idle_config,
            on_config_change=None,
            on_idle_change=None,
            on_buttons_change=None,
            stop_event=self.stop_event,
            activate_discord=self.activate_discord,
            on_tick=self.poll,
            on_quit=self.request_shutdown,
            detachable=True,
            dry_run=self._dry_run,
            verbose=self._verbose,
        )
