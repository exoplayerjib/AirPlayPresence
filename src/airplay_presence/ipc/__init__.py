"""Unix-socket IPC for daemonized AirPlayPresence and attachable TUIs."""

from .client import ControlClient, RemoteUiSession
from .protocol import DEFAULT_CONTROL_SOCKET, DaemonUnavailableError, RpcError
from .server import ControlServer

__all__ = [
    "ControlClient",
    "ControlServer",
    "DEFAULT_CONTROL_SOCKET",
    "DaemonUnavailableError",
    "RemoteUiSession",
    "RpcError",
]
