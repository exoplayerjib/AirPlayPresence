from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TrackMetadata:
    """Canonical track metadata independent of source (DMAP or text file)."""

    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    genre: str = ""

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.title, self.artist, self.album)

    @property
    def art_key(self) -> tuple[str, str]:
        return (self.title, self.artist)

    @property
    def owner_key(self) -> str:
        return (self.album or self.title).strip().lower()

    @property
    def has_track(self) -> bool:
        return bool(self.title)

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {}
        if self.title:
            data["title"] = self.title
        if self.artist:
            data["artist"] = self.artist
        if self.album:
            data["album"] = self.album
        if self.album_artist:
            data["album artist"] = self.album_artist
        if self.genre:
            data["genre"] = self.genre
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> TrackMetadata:
        if not raw:
            return cls()
        return cls(
            title=str(raw.get("title") or ""),
            artist=str(raw.get("artist") or ""),
            album=str(raw.get("album") or ""),
            album_artist=str(raw.get("album artist") or raw.get("album_artist") or ""),
            genre=str(raw.get("genre") or ""),
        )


@dataclass(frozen=True)
class PlaybackProgress:
    """Playback position and track duration in seconds."""

    position: float
    duration: float


@dataclass(frozen=True)
class CoverArt:
    """Validated cover art payload kept in memory."""

    data: bytes
    digest: str
    mime: str = "image/jpeg"
    updated_at: float = 0.0


@dataclass(frozen=True)
class TunnelSnapshot:
    """Immutable lock-safe snapshot of the cover-art tunnel state."""

    enabled: bool
    status: str
    url: str | None
    generation: int
    ready: bool
    port: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "status": self.status,
            "url": self.url,
            "generation": self.generation,
            "ready": self.ready,
            "port": self.port,
        }


@dataclass(frozen=True)
class ArtCacheEntry:
    """Structured snapshot of a cached cover-art entry."""

    title: str
    artist: str
    url: str
    source: str
    age: float
    ttl_left: float
    generation: int
    current: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "artist": self.artist,
            "url": self.url,
            "source": self.source,
            "age": self.age,
            "ttl_left": self.ttl_left,
            "generation": self.generation,
            "current": self.current,
        }


@dataclass(frozen=True)
class AirPlayStatus:
    """Status snapshot for the AirPlay receiver component."""

    mode: str  # "native" | "file" | "disabled"
    running: bool
    pid: int | None = None
    returncode: int | None = None
    client_name: str | None = None
    error: str | None = None
    port: int | None = None
