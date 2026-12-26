"""Framing and shared constants for the daemon control Unix socket."""

from __future__ import annotations

import json
import socket
from enum import Enum
from pathlib import Path
from typing import Any

DEFAULT_CONTROL_SOCKET = "/tmp/airplay-presence-control.sock"
DEFAULT_MAX_MESSAGE_BYTES = 8 * 1024 * 1024


class RpcError(Exception):
    """Error returned by the daemon control server."""

    def __init__(self, message: str, error_type: str | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type


class DaemonUnavailableError(Exception):
    """Raised when the daemon control socket cannot be reached or dropped."""


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def encode_message(payload: dict[str, Any]) -> bytes:
    """Serialize a dict as a single newline-terminated UTF-8 JSON frame."""
    return (json.dumps(payload, default=_json_default, separators=(",", ":")) + "\n").encode("utf-8")


def send_message(sock: socket.socket, payload: dict[str, Any]) -> None:
    """Write a complete JSON line frame to ``sock``."""
    sock.sendall(encode_message(payload))


def recv_message(
    sock: socket.socket,
    buf: bytearray | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> tuple[dict[str, Any], bytearray]:
    """Read a single newline-terminated UTF-8 JSON object from ``sock``.

    Returns ``(message_dict, remaining_buffer)``. Raises
    ``DaemonUnavailableError`` on EOF or truncated/oversized frames.
    """
    if buf is None:
        buf = bytearray()
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw = bytes(buf[:nl])
            del buf[: nl + 1]
            if len(raw) > max_bytes:
                raise DaemonUnavailableError("RPC frame exceeded maximum size")
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DaemonUnavailableError(f"malformed RPC frame: {exc}") from exc
            if not isinstance(data, dict):
                raise DaemonUnavailableError("RPC frame must be a JSON object")
            return data, buf
        if len(buf) > max_bytes:
            raise DaemonUnavailableError("RPC frame exceeded maximum size")
        chunk = sock.recv(65536)
        if not chunk:
            raise DaemonUnavailableError("control socket closed")
        buf.extend(chunk)
