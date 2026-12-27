"""Unix-socket JSON-RPC server exposing live daemon state to attached TUIs."""

from __future__ import annotations

import logging
import os
import socket
import threading
from pathlib import Path
from typing import Any

from ..core.events import ConfigUpdated
from .protocol import DaemonUnavailableError, recv_message, send_message

log = logging.getLogger("airplay-presence")


class ControlServer:
    """Daemon-side AF_UNIX server serving snapshots and UI control actions."""

    def __init__(
        self,
        socket_path: str | Path,
        container: Any,
        ring: Any,
        *,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._container = container
        self._ring = ring
        self._dry_run = bool(dry_run)
        self._verbose = bool(verbose)
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._clients_lock = threading.Lock()
        self._clients: set[socket.socket] = set()

    def _probe_existing(self) -> bool:
        """Return True if another live process is accepting connections on the socket."""
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(str(self.socket_path))
            return True
        except OSError:
            return False
        finally:
            try:
                probe.close()
            except OSError:
                pass

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            if self._probe_existing():
                raise RuntimeError(f"control socket already in use: {self.socket_path}")
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self.socket_path))
            os.chmod(str(self.socket_path), 0o600)
            srv.listen(8)
            srv.settimeout(0.5)
        except Exception:
            try:
                srv.close()
            except OSError:
                pass
            raise

        self._sock = srv
        self._stop.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="control-rpc",
            daemon=True,
        )
        self._accept_thread.start()
        log.debug("control socket listening at %s (mode 0600)", self.socket_path)

    def shutdown(self) -> None:
        self._stop.set()
        srv = self._sock
        self._sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for conn in clients:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            srv = self._sock
            if srv is None:
                return
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                continue
            conn.settimeout(30.0)
            with self._clients_lock:
                self._clients.add(conn)
            threading.Thread(
                target=self._serve_client,
                args=(conn,),
                name="control-rpc-client",
                daemon=True,
            ).start()

    def _serve_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    req, buf = recv_message(conn, buf)
                except socket.timeout:
                    continue
                except (DaemonUnavailableError, OSError):
                    return
                req_id = req.get("id")
                method = req.get("method")
                params = req.get("params") or {}
                if not isinstance(method, str) or not isinstance(params, dict):
                    resp = {
                        "id": req_id,
                        "ok": False,
                        "error": "invalid request",
                        "error_type": "ValueError",
                    }
                else:
                    try:
                        result = self._dispatch(method, params)
                        resp = {"id": req_id, "ok": True, "result": result}
                    except ValueError as exc:
                        resp = {
                            "id": req_id,
                            "ok": False,
                            "error": str(exc),
                            "error_type": "ValueError",
                        }
                    except Exception as exc:
                        log.debug("control RPC %s failed", method, exc_info=True)
                        resp = {
                            "id": req_id,
                            "ok": False,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        }
                try:
                    send_message(conn, resp)
                except OSError:
                    return
        finally:
            with self._clients_lock:
                self._clients.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {"ok": True}
        if method == "snapshot":
            return self._build_snapshot(int(params.get("log_since", 0)))
        if method == "spectrum":
            levels = self._container.airplay.spectrum(int(params.get("bands", 32)))
            if levels is None:
                return {"levels": None}
            # five decimals are far below one bar step and halve the frame size
            return {"levels": [[round(v, 5) for v in channel] for channel in levels]}
        if method == "cache_entries":
            return {"entries": self._container.artwork.cache_entries()}
        if method == "ring_clear":
            self._ring.clear()
            return {
                "last_seq": self._ring.last_seq(),
                "trouble_total": self._ring.trouble_total(),
            }
        if method == "config_set":
            mapping = params.get("mapping")
            if not isinstance(mapping, dict):
                raise ValueError("mapping must be a dict")
            saved = self._container.config.set(mapping)
            self._container.bus.publish(ConfigUpdated(kind="presence"))
            return {"saved": saved, "revision": int(self._container.config.revision)}
        if method == "config_set_buttons":
            mapping = params.get("mapping")
            if not isinstance(mapping, dict):
                raise ValueError("mapping must be a dict")
            saved = self._container.config.set_buttons(mapping)
            self._container.bus.publish(ConfigUpdated(kind="buttons"))
            return {"saved": saved, "revision": int(self._container.config.revision)}
        if method == "idle_config_set":
            mapping = params.get("mapping")
            if not isinstance(mapping, dict):
                raise ValueError("mapping must be a dict")
            saved = self._container.idle_config.set(mapping)
            self._container.bus.publish(ConfigUpdated(kind="idle"))
            return {"saved": saved, "revision": int(self._container.idle_config.revision)}
        if method == "idle_config_reload":
            changed = self._container.idle_config.reload_if_changed()
            return {
                "changed": bool(changed),
                "data": self._container.idle_config.get(),
                "revision": int(self._container.idle_config.revision),
            }
        if method == "webui_launch":
            webui = self._container.webui
            url = webui.launch()
            return {
                "url": url,
                "running": bool(webui.running),
                "last_error": webui.last_error,
            }
        if method == "webui_open_browser":
            return {"opened": bool(self._container.webui.open_browser())}
        if method == "webui_stop":
            webui = self._container.webui
            webui.stop()
            return {"running": bool(webui.running)}
        if method == "activate_discord":
            reason = str(params.get("reason") or "approved in the terminal UI")
            return {"activated": bool(self._container.activate_discord(reason))}
        if method == "shutdown":
            self._container.stop_event.set()
            return {"ok": True}
        raise ValueError(f"unknown RPC method: {method}")

    def _build_snapshot(self, log_since: int) -> dict[str, Any]:
        c = self._container
        c.idle_config.reload_if_changed()

        bridge = c.bridge
        webui = c.webui
        mpris = c.mpris
        uxplay_data: dict[str, Any] | None = None
        if not getattr(c.args, "no_uxplay", False):
            handle = c.airplay.tui_handle()[0]
            uxplay_data = {
                "pid": handle.pid,
                "is_embedded": bool(handle.is_embedded),
                "returncode": handle.poll(),
            }

        lines = [
            [ln.formatted, ln.seq, ln.levelno, ln.levelname, ln.message, ln.created]
            for ln in self._ring.since(log_since)
        ]

        return {
            "running": not c.stop_event.is_set(),
            "dry_run": self._dry_run,
            "verbose": self._verbose,
            "config_path": str(c.config_path),
            "cover_path": str(c.image_path),
            "idle_config_path": str(c.idle_config.path),
            "state": c.state.snapshot(),
            "payload": c.state.payload(),
            "idle_payload": c.state.idle_payload(),
            "bridge": {
                "status": getattr(bridge, "status", "connected" if bridge.connected else "connecting"),
                "connected": bool(bridge.connected),
                "activated": bool(bridge.activated),
                "gate_required": bool(getattr(bridge, "gate_required", False)),
                "ipc_open": bool(getattr(bridge, "ipc_open", False)),
                "activation_reason": getattr(bridge, "activation_reason", None),
                "last_send_age": bridge.last_send_age,
            },
            "tunnel": c.tunnel.snapshot(),
            "mpris": None if mpris is None else {"is_connected": bool(getattr(mpris, "is_connected", False))},
            "webui": {
                "enabled": bool(getattr(webui, "enabled", True)),
                "running": bool(webui.running),
                "url": webui.url,
                "port": webui.port,
                "last_error": webui.last_error,
                "browser_allowed": bool(getattr(webui, "browser_allowed", True)),
            },
            "uxplay": uxplay_data,
            "local_art": c.local_art.cover_info() if c.local_art is not None else None,
            "artwork": {
                "itunes": bool(getattr(c.artwork, "itunes", False)),
                "has_deezer": getattr(c.artwork, "deezer", None) is not None,
                "last_failure_kind": getattr(c.artwork, "last_failure_kind", None),
            },
            "config": {
                "data": c.config.get(),
                "revision": int(getattr(c.config, "revision", 0)),
            },
            "idle_config": {
                "data": c.idle_config.get(),
                "revision": int(getattr(c.idle_config, "revision", 0)),
            },
            "ring": {
                "capacity": self._ring.capacity,
                "last_seq": self._ring.last_seq(),
                "trouble_total": self._ring.trouble_total(),
                "lines": lines,
            },
        }
