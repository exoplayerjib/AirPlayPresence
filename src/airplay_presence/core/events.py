from __future__ import annotations

from dataclasses import dataclass
from typing import Union

from .models import TrackMetadata, TunnelSnapshot


@dataclass(frozen=True)
class TrackChanged:
    metadata: TrackMetadata | None


@dataclass(frozen=True)
class CoverArtReceived:
    data: bytes


@dataclass(frozen=True)
class ProgressUpdated:
    position: float
    duration: float


@dataclass(frozen=True)
class PlaybackStateChanged:
    state: str  # "playing" | "paused" | "stopped" | "flushed"


@dataclass(frozen=True)
class ClientConnectionChanged:
    connected: bool
    client_name: str = ""


@dataclass(frozen=True)
class TunnelStateChanged:
    snapshot: TunnelSnapshot


@dataclass(frozen=True)
class ArtworkResolved:
    key: tuple[str, str]
    url: str | None


@dataclass(frozen=True)
class ConfigUpdated:
    kind: str  # "presence" | "idle" | "buttons"


@dataclass(frozen=True)
class DiscordActivated:
    reason: str


DomainEvent = Union[
    TrackChanged,
    CoverArtReceived,
    ProgressUpdated,
    PlaybackStateChanged,
    ClientConnectionChanged,
    TunnelStateChanged,
    ArtworkResolved,
    ConfigUpdated,
    DiscordActivated,
]
