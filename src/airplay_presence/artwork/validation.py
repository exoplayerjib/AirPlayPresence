from __future__ import annotations

import hashlib
from pathlib import Path

from ..constants import IDLE_IMAGE_MAX_BYTES, MIN_ART_BYTES

_IDLE_IMAGE_CACHE: dict[str, tuple[tuple[int, int, int], bool, str | None]] = {}
_IDLE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def valid_art_bytes(data: bytes) -> bool:
    return len(data) >= MIN_ART_BYTES and data[:2] == b"\xff\xd8" and b"\xff\xd9" in data[-4:]


def detect_image_mime(data: bytes) -> str | None:
    """Recognise the formats Discord accepts for a custom presence image."""
    if len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def idle_image_target(value: str | None, base_dir: Path | None = None) -> tuple[str, Path | None]:
    """Classify a configured image: url, asset, local, or none (plus its path)."""
    text = (value or "").strip()
    if not text:
        return "none", None
    if text.lower().startswith(("http://", "https://")):
        return "url", None
    path = Path(text)
    try:
        path = path.expanduser()
    except RuntimeError:  # unknown ~user: a path that leads nowhere
        return "local", path
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    if text.startswith(("/", "~", "./", "../")) or "/" in text or "\\" in text:
        return "local", path
    try:
        exists = path.exists()
    except OSError:  # name too long for a file (raised before Python 3.14)
        exists = False
    if exists or path.suffix.lower() in _IDLE_IMAGE_SUFFIXES:
        return "local", path
    return "asset", None


def read_idle_image(value: str | None, base_dir: Path | None = None) -> tuple[bytes, str] | None:
    """The configured local image bytes + mime type, or None if missing/invalid."""
    kind, path = idle_image_target(value, base_dir)
    if kind != "local" or path is None:
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read(IDLE_IMAGE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > IDLE_IMAGE_MAX_BYTES:
        return None
    mime = detect_image_mime(data)
    return (data, mime) if mime else None


def local_idle_image_tag(path: Path) -> str | None:
    """Stamp-cached validity check returning a short opaque content tag."""
    try:
        stat = path.stat()
    except OSError:
        return None
    stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    key = str(path)
    cached = _IDLE_IMAGE_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[2] if cached[1] else None
    ok = False
    if 0 < stat.st_size <= IDLE_IMAGE_MAX_BYTES:
        try:
            with path.open("rb") as handle:
                ok = detect_image_mime(handle.read(16)) is not None
        except OSError:
            ok = False
    tag: str | None = None
    if ok:
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = key
        raw = f"{resolved}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}".encode()
        tag = hashlib.sha256(raw).hexdigest()[:12]
    _IDLE_IMAGE_CACHE[key] = (stamp, ok, tag)
    return tag


def local_idle_image_ok(path: Path) -> bool:
    """Cheap, stamp-cached validity check for the worker's heartbeat path."""
    return local_idle_image_tag(path) is not None
