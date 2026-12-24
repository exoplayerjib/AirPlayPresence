from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from ..constants import ART_SETTLE_TIMEOUT, DEEZER_SEARCH_URL
from ..core.clock import Clock, SystemClock
from .validation import valid_art_bytes

log = logging.getLogger("airplay-presence")


def norm_text(value: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value.lower()) if ch.isalnum()
    )


def _default_http_get(url: str, timeout: float = 10.0) -> dict | None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "airplay-presence/2.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


class InMemoryLocalArtSource:
    """Stores live AirPlay cover art bytes in memory (with optional file fallback).

    Eliminates temp-file races and placeholder settle polling in native
    in-process mode, while preserving the per-digest owner guard so a previous
    track's cover cannot attach to a new album.
    """

    def __init__(
        self,
        tunnel,
        image_path: Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.tunnel = tunnel
        self._image_path = image_path
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._owners: dict[str, str] = {}
        self._current_digest: str | None = None
        self._live_bytes: bytes | None = None
        self._live_digest: str | None = None
        self._live_updated_at: float | None = None
        self._active_seq = 0
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    @property
    def current_digest(self) -> str | None:
        with self._lock:
            return self._current_digest

    @property
    def active_seq(self) -> int:
        with self._lock:
            return self._active_seq

    def begin_track(self) -> int:
        with self._lock:
            self._active_seq += 1
            return self._active_seq

    def is_stale(self, seq: int) -> bool:
        with self._lock:
            return seq != self._active_seq

    def clear_current(self, seq: int | None = None) -> None:
        with self._lock:
            if seq is not None and seq != self._active_seq:
                return
            self._current_digest = None

    def update_bytes(self, data: bytes) -> bool:
        """Accept raw cover art bytes from the AirPlay receiver."""
        if not data or not valid_art_bytes(data):
            return False
        digest = hashlib.sha256(data).hexdigest()
        now = self._clock.time()
        with self._lock:
            self._live_bytes = bytes(data)
            self._live_digest = digest
            self._live_updated_at = now
        return True

    def current_bytes(self) -> bytes | None:
        """Return valid cover JPEG bytes from memory, falling back to disk."""
        with self._lock:
            data = self._live_bytes
        if data is not None and valid_art_bytes(data):
            return data
        if self._image_path is not None:
            try:
                disk = self._image_path.read_bytes()
            except OSError:
                return None
            if valid_art_bytes(disk):
                return disk
        return None

    def art_stamp(self) -> str:
        """Stable fingerprint for Web UI cache-busting."""
        with self._lock:
            if self._live_digest is not None:
                return self._live_digest[:12]
        if self._image_path is not None:
            try:
                st = self._image_path.stat()
            except OSError:
                return ""
            return f"{st.st_size}-{st.st_mtime_ns}"
        return ""

    def cover_info(self) -> dict:
        with self._lock:
            if self._live_bytes is not None:
                age = max(0.0, self._clock.time() - (self._live_updated_at or self._clock.time()))
                return {
                    "exists": True,
                    "size": len(self._live_bytes),
                    "valid": valid_art_bytes(self._live_bytes),
                    "empty": not self._live_bytes,
                    "age": age,
                    "source": "memory",
                }
        if self._image_path is not None:
            try:
                st = self._image_path.stat()
                data = self._image_path.read_bytes()
            except OSError:
                return {"exists": False, "size": 0, "valid": False, "empty": True, "age": 0.0, "source": "file"}
            return {
                "exists": True,
                "size": len(data),
                "valid": bool(data) and valid_art_bytes(data),
                "empty": not data,
                "age": max(0.0, self._clock.time() - st.st_mtime),
                "source": "file",
            }
        return {"exists": False, "size": 0, "valid": False, "empty": True, "age": 0.0, "source": "memory"}

    def _read_candidate(self, accept=None) -> bytes | None:
        data = self.current_bytes()
        if data is None:
            return None
        return data if accept is None or accept(data) else None

    def _wait_candidate(self, timeout: float = ART_SETTLE_TIMEOUT, accept=None, abort=None) -> bytes | None:
        deadline = self._clock.monotonic() + timeout
        while True:
            if abort is not None and abort():
                return None
            data = self._read_candidate(accept=accept)
            if data is not None:
                return data
            if self._clock.monotonic() >= deadline:
                return None
            self._clock.sleep(0.5)

    def _accepts(self, data: bytes, owner: str) -> bool:
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            known = self._owners.get(digest)
        return known is None or known == owner

    def _claim(self, data: bytes, owner: str | None, seq: int | None) -> str | None:
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            if seq is not None and seq != self._active_seq:
                return None
            if owner is not None:
                known = self._owners.get(digest)
                if known is not None and known != owner:
                    return None
                self._owners.setdefault(digest, owner)
            self._current_digest = digest
        return digest

    def url_and_digest(
        self,
        wait: bool = True,
        owner: str | None = None,
        seq: int | None = None,
    ) -> tuple[str, str, int] | None:
        if not self.tunnel.enabled:
            self.last_failure_kind = "disabled"
            return None
        gen = self.tunnel.generation
        url = self.tunnel.url
        if url is None:
            self.last_failure_kind = "no-file"
            return None
        abort = None if seq is None else (lambda: self.is_stale(seq))
        accept = None if owner is None else (lambda data: self._accepts(data, owner))
        data = (
            self._wait_candidate(accept=accept, abort=abort)
            if wait
            else self._read_candidate(accept=accept)
        )
        if data is None:
            self.last_failure_kind = "no-file"
            return None
        digest = self._claim(data, owner, seq)
        if digest is None:
            self.last_failure_kind = "no-file"
            return None
        if self.tunnel.generation != gen:
            self.last_failure_kind = "no-file"
            return None
        self.last_failure_kind = None
        return f"{url}/art?h={digest[:12]}", digest, gen

    def url_for(self, wait: bool = True, owner: str | None = None) -> str | None:
        resolved = self.url_and_digest(wait=wait, owner=owner)
        return resolved[0] if resolved is not None else None


class ITunesArtSource:
    """Fallback art source querying Apple's iTunes Search API."""

    def __init__(self, http_get: Callable[[str], dict | None] | None = None) -> None:
        self._http_get = http_get if http_get is not None else _default_http_get

    def lookup(self, title: str, artist: str) -> str | None:
        if not title:
            return None
        term = f"{title} {artist}".strip()
        params = urllib.parse.urlencode({"term": term, "entity": "song", "limit": "5"})
        try:
            data = self._http_get(f"https://itunes.apple.com/search?{params}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("iTunes lookup failed: %s", exc)
            return None
        if not isinstance(data, dict):
            return None
        want_title = norm_text(title)
        artist_tokens = {t for t in re.split(r"\W+", artist.lower()) if len(t) >= 3}
        for result in data.get("results", []):
            if norm_text(result.get("trackName", "")) != want_title:
                continue
            result_artist = result.get("artistName", "").lower()
            if artist_tokens and not any(tok in result_artist for tok in artist_tokens):
                continue
            art = result.get("artworkUrl100")
            if art:
                url = art.replace("100x100bb", "1000x1000bb")
                log.info("artwork from iTunes: %s", url)
                return url
        log.info("no iTunes match for %r", title)
        return None


class DeezerArtSource:
    """Fallback art source querying Deezer's keyless public track search API."""

    SEARCH_URL = DEEZER_SEARCH_URL

    def __init__(self, http_get: Callable[[str], dict | None] | None = None) -> None:
        self._http_get = http_get if http_get is not None else _default_http_get

    def lookup(self, title: str, artist: str) -> str | None:
        if not title:
            return None
        params = urllib.parse.urlencode({"limit": "5", "q": f"{artist} {title}".strip()})
        try:
            data = self._http_get(f"{self.SEARCH_URL}?{params}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("deezer search failed: %s", exc)
            return None
        if not isinstance(data, dict):
            return None
        if data.get("error"):
            log.warning("deezer search error: %r", data["error"])
            return None
        url = self._pick(data, title, artist)
        if url:
            log.info("artwork from Deezer: %s", url)
        else:
            log.info("no Deezer match for %r", title)
        return url

    @staticmethod
    def _pick(data: dict, title: str, artist: str) -> str | None:
        want_title = norm_text(title)
        artist_tokens = {t for t in re.split(r"\W+", artist.lower()) if len(t) >= 3}
        for item in data.get("data") or []:
            got_title = norm_text(item.get("title", ""))
            if not got_title or not (
                got_title.startswith(want_title) or want_title.startswith(got_title)
            ):
                continue
            artist_name = (item.get("artist") or {}).get("name", "").lower()
            if artist_tokens and not any(tok in artist_name for tok in artist_tokens):
                continue
            album = item.get("album") or {}
            for key in ("cover_xl", "cover_big", "cover_medium"):
                url = album.get(key)
                if url:
                    return url
        return None
