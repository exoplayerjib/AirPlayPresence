from __future__ import annotations

import logging
import hashlib
import itertools
import json
import queue
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .constants import (
    ART_TTL,
    DEEZER_SEARCH_URL,
    IDLE_IMAGE_MAX_BYTES,
    MIN_ART_BYTES,
    ART_SETTLE_TIMEOUT,
)


log = logging.getLogger("airplay-presence")

def valid_art_bytes(data: bytes) -> bool:
    return len(data) >= MIN_ART_BYTES and data[:2] == b"\xff\xd8" and b"\xff\xd9" in data[-4:]

_IDLE_IMAGE_CACHE: dict[str, tuple[tuple[int, int, int], bool, str | None]] = {}
_IDLE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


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
    path = Path(text).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    if text.startswith(("/", "~", "./", "../")) or "/" in text or "\\" in text:
        return "local", path
    if path.exists() or path.suffix.lower() in _IDLE_IMAGE_SUFFIXES:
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
    """Stamp-cached validity check returning a short opaque content tag.

    The tag hashes (resolved path, inode, size, mtime_ns) so swapping or
    editing the local idle image changes the tunnel URL without exposing
    the local path; invalid or missing files return None.
    """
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

_image_nonce = itertools.count(1)


def fresh_image_url(url: str) -> str:
    # the nonce must append safely to URLs that already carry a query string
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={next(_image_nonce)}"


class ImageUrlNonce:
    """Stable `?v=` nonce for a Discord image URL.

    Discord's proxy caches an asset by its full URL, so re-stamping the nonce
    on every presence send forces a re-download and visibly flickers the
    image. Keep the nonced URL while the resolved image is unchanged and
    re-stamp only when it changes (track/art/tunnel) or after `refresh`
    seconds, which still bounds how long a flaked first fetch can stay pinned
    as the grey "?" tile.
    """

    def __init__(self, refresh: float):
        self.refresh = refresh
        self._raw: str | None = None
        self._url: str | None = None
        self._at = 0.0

    def url_for(self, raw: str | None, now: float | None = None) -> str | None:
        if not raw:
            # keep the last nonced URL: a temporary cache miss (e.g. ART_TTL
            # expiry while the art thread re-resolves) must not mint a new
            # nonce when the same image comes back
            return None
        if now is None:
            now = time.monotonic()
        if raw != self._raw or self._url is None or now - self._at >= self.refresh:
            self._raw = raw
            self._url = fresh_image_url(raw)
            self._at = now
        return self._url


def read_valid_art(path: Path, accept=None) -> bytes | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not valid_art_bytes(data):
        return None
    return data if accept is None or accept(data) else None


def wait_valid_art(
    path: Path,
    timeout: float = ART_SETTLE_TIMEOUT,
    accept=None,
    abort=None,
) -> bytes | None:
    deadline = time.monotonic() + timeout
    while True:
        if abort is not None and abort():
            return None
        data = read_valid_art(path, accept)
        if data is not None:
            return data
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


class LocalArtSource:
    """Resolves the local -ca cover file into a public URL via the tunnel.

    No upload ever happens: Discord fetches the exact bytes uxplay wrote,
    through Cloudflare. Each URL carries a short SHA-256 content tag
    (`/art?h=<digest12>`) so ImageUrlNonce keeps the same nonce across
    heartbeats and same-album tracks, yet mints a fresh one immediately when
    the cover bytes change. Failures are always "no-file" class (tunnel not
    ready / file absent/placeholder/stale) — the next heartbeat retries,
    there is no server to rate-limit us."""

    def __init__(self, tunnel, image_path: Path):
        self.tunnel = tunnel
        self._image_path = image_path
        # digest -> album (or title) of the track the art was first accepted
        # for: uxplay leaves the previous track's cover in place until the new
        # one arrives, and that stale image must not serve the new track
        self._owners: dict[str, str] = {}
        self._current_digest: str | None = None
        self._active_seq = 0
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    @property
    def current_digest(self) -> str | None:
        """SHA-256 digest of the last accepted local cover file, if any."""
        with self._lock:
            return self._current_digest

    @property
    def active_seq(self) -> int:
        with self._lock:
            return self._active_seq

    def begin_track(self) -> int:
        """Advance the track sequence so superseded art polls stop claiming."""
        with self._lock:
            self._active_seq += 1
            return self._active_seq

    def is_stale(self, seq: int) -> bool:
        with self._lock:
            return seq != self._active_seq

    def clear_current(self, seq: int | None = None) -> None:
        """Forget the current local digest (e.g. when an external cover wins)."""
        with self._lock:
            if seq is not None and seq != self._active_seq:
                return
            self._current_digest = None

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
            wait_valid_art(self._image_path, accept=accept, abort=abort)
            if wait
            else read_valid_art(self._image_path, accept=accept)
        )
        if data is None:
            self.last_failure_kind = "no-file"
            return None
        digest = self._claim(data, owner, seq)
        if digest is None:
            self.last_failure_kind = "no-file"
            return None
        if self.tunnel.generation != gen:
            # endpoint changed while reading/polling: let the caller retry
            self.last_failure_kind = "no-file"
            return None
        self.last_failure_kind = None
        return f"{url}/art?h={digest[:12]}", digest, gen

    def url_for(self, wait: bool = True, owner: str | None = None) -> str | None:
        resolved = self.url_and_digest(wait=wait, owner=owner)
        return resolved[0] if resolved is not None else None


def norm_text(value: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value.lower()) if ch.isalnum()
    )


class DeezerLookup:
    """Fallback art source: Deezer's public search API (keyless, no account).

    One GET per lookup; returns the best album cover for the track
    (cover_xl is 1000x1000 on e-cdns-images.dzcdn.net, a public CDN).
    Deezer's artist:"..."/track:"..." field filters return nothing, so
    the query is plain terms; matching reuses the iTunes rules with one
    relaxation — normalized titles may be prefixes of each other in
    EITHER direction: Deezer titles carry suffixes like "(from GTAVI:
    The Album)", and ours do too ("Break Free (feat. Zedd)" matches
    Deezer's plain "Break Free"). Artist-token overlap still guards
    against cover versions."""

    SEARCH_URL = DEEZER_SEARCH_URL

    def lookup(self, title: str, artist: str) -> str | None:
        if not title:
            return None
        params = urllib.parse.urlencode({"limit": "5", "q": f"{artist} {title}".strip()})
        request = urllib.request.Request(
            f"{self.SEARCH_URL}?{params}",
            headers={"User-Agent": "airplay-presence/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("deezer search failed: %s", exc)
            return None
        # deezer reports quota/rate problems as HTTP 200 + an error object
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


class ArtworkResolver:
    """Resolves cover art per track: local file via tunnel, then searches.

    Resolution chain per track: local -ca file served through the
    Cloudflare tunnel → iTunes Search (if enabled) → Deezer public search
    (if enabled). The first source that returns a URL wins. Nothing is
    uploaded anywhere.

    The only failure kind is "no-file" (tunnel not ready, or the cover
    file is absent/empty/placeholder/stale): the next heartbeat retries.
    Cached URLs carry the tunnel generation and (for local tunnel art) the
    accepted file's SHA-256 digest, so a cloudflared restart invalidates dead
    tunnel hosts and replaying an earlier track waits for -ca to hold that
    track's cover instead of serving whatever is currently on disk.
    """

    def __init__(
        self,
        local: LocalArtSource,
        itunes: bool = False,
        deezer: "DeezerLookup | None" = None,
    ):
        self.local = local
        self.itunes = itunes
        self.deezer = deezer
        self._cache: dict[tuple[str, str], tuple[str, float, int, str | None]] = {}
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    def begin_track(self) -> int:
        """Advance the active-track sequence so stale art polls abort."""
        return self.local.begin_track()

    def _cached(self, key: tuple[str, str], now: float) -> str | None:
        with self._lock:
            cached = self._cache.get(key)
        if (
            cached
            and now - cached[1] < ART_TTL
            and cached[2] == self.local.tunnel.generation
            and (cached[3] is None or cached[3] == self.local.current_digest)
        ):
            return cached[0]
        return None

    def cached_url(self, meta: dict) -> str | None:
        """Cache-only lookup for the worker loop: no file reads, no network —
        safe to call any time; the art thread owns blocking resolution."""
        key = (meta.get("title") or "", meta.get("artist") or "")
        return self._cached(key, time.monotonic())

    def try_local_url(self, meta: dict) -> str | None:
        """Single non-blocking local-art read for track transitions.

        Avoids flashing large_image=None when -ca is already updated on disk
        by the time the debounced metadata job runs. Heartbeats stay strictly
        on cached_url() (zero disk I/O).
        """
        title = meta.get("title") or ""
        artist = meta.get("artist") or ""
        key = (title, artist)
        owner = (meta.get("album") or title).strip().lower()
        seq = self.local.active_seq
        resolved = self.local.url_and_digest(wait=False, owner=owner, seq=seq)
        if resolved is None:
            return None
        url, digest, gen = resolved
        with self._lock:
            self._cache[key] = (url, time.monotonic(), gen, digest)
        self.last_failure_kind = None
        return url

    @property
    def tunnel_generation(self) -> int:
        """Current tunnel endpoint generation: bumped on every public-URL
        change (ready / lost / restart), constant while the tunnel is
        disabled. The worker watches it so an endpoint change refreshes art
        immediately instead of waiting for the next heartbeat."""
        return self.local.tunnel.generation

    def url_for(
        self,
        meta: dict,
        image_path: Path,
        wait: bool = True,
        seq: int | None = None,
    ) -> str | None:
        title = meta.get("title") or ""
        artist = meta.get("artist") or ""
        key = (title, artist)
        now = time.monotonic()
        cached = self._cached(key, now)
        if cached:
            self.last_failure_kind = None
            return cached
        if seq is not None and self.local.is_stale(seq):
            return None
        # uxplay keeps the previous track's cover in the -ca file until the
        # new one arrives; a cover first accepted for another album is stale
        # and must not be served under this track
        owner = (meta.get("album") or title).strip().lower()
        resolved = self.local.url_and_digest(wait=wait, owner=owner, seq=seq)
        local_digest: str | None = None
        gen = self.local.tunnel.generation
        url: str | None = None
        if resolved is not None:
            url, local_digest, gen = resolved
        if seq is not None and self.local.is_stale(seq):
            return None
        if not url and self.itunes:
            url = self._lookup_itunes(title, artist)
        if not url and self.deezer is not None:
            url = self.deezer.lookup(title, artist)
        if seq is not None and self.local.is_stale(seq):
            return None
        if url:
            if local_digest is None:
                # external cover won: -ca may receive this track's art later
                # without LocalArtSource reading it, so don't trust an older
                # digest as still representing the file on disk
                self.local.clear_current(seq=seq)
            with self._lock:
                self._cache[key] = (url, time.monotonic(), gen, local_digest)
            self.last_failure_kind = None
            return url
        self.last_failure_kind = self.local.last_failure_kind or "no-file"
        return None

    def cache_info(self) -> list[tuple[str, float]]:
        now = time.monotonic()
        with self._lock:
            return [(f"{k[0][:20]}|{k[1][:20]}", now - t) for k, (_, t, _, _) in self._cache.items()]

    def source_of(self, url: str | None) -> str:
        """Human label for an art URL (used by the TUI cache submenu)."""
        if not url:
            return "-"
        tunnel_url = self.local.tunnel.url
        if tunnel_url and url.startswith(tunnel_url):
            return "local (tunnel)"
        host = urllib.parse.urlsplit(url).netloc.lower()
        if "mzstatic" in host or "itunes" in host:
            return "iTunes"
        if "dzcdn" in host or "deezer" in host:
            return "Deezer"
        return host or "external"

    def cache_entries(self) -> list[dict]:
        """Structured cache snapshot for the TUI's hidden art-cache submenu."""
        now = time.monotonic()
        generation = self.local.tunnel.generation
        current_digest = self.local.current_digest
        with self._lock:
            items = list(self._cache.items())
        rows: list[dict] = []
        for (title, artist), (url, cached_at, cached_gen, local_digest) in items:
            age = now - cached_at
            digest_ok = local_digest is None or local_digest == current_digest
            rows.append(
                {
                    "title": title or "-",
                    "artist": artist or "-",
                    "url": url,
                    "source": self.source_of(url),
                    "age": max(0.0, age),
                    "ttl_left": max(0.0, ART_TTL - age),
                    "generation": cached_gen,
                    "current": cached_gen == generation and age < ART_TTL and digest_ok,
                }
            )
        rows.sort(key=lambda row: row["age"])
        return rows

    def _lookup_itunes(self, title: str, artist: str) -> str | None:
        if not title:
            return None
        term = f"{title} {artist}".strip()
        params = urllib.parse.urlencode({"term": term, "entity": "song", "limit": "5"})
        request = urllib.request.Request(
            f"https://itunes.apple.com/search?{params}",
            headers={"User-Agent": "airplay-presence/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("iTunes lookup failed: %s", exc)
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


class ArtWorker:
    """Dedicated thread for all blocking artwork work: art-settle polling
    and the iTunes/Deezer search requests.

    The worker loop stays free: it submits requests via request() (a
    cache-only lookup decides whether one is needed) and receives results
    as ("art", (title, artist), url) jobs in its queue. Result application —
    MPRIS republish, payload rebuild, Discord send — stays on the worker
    thread; only the network waits live here."""

    def __init__(
        self,
        resolver: ArtworkResolver,
        image_path: Path,
        submit,
        stop_event: threading.Event,
    ) -> None:
        self._resolver = resolver
        self._image_path = image_path
        self._submit = submit
        self._stop_event = stop_event
        self._requests: "queue.Queue[tuple[dict, int]]" = queue.Queue()
        self._thread: threading.Thread | None = None

    def request(self, meta: dict) -> None:
        self._requests.put((dict(meta), self._resolver.local.active_seq))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="artwork", daemon=True)
        self._thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                meta, seq = self._requests.get(timeout=0.5)
            except queue.Empty:
                continue
            # drain to the newest request: only the latest track matters
            while True:
                try:
                    meta, seq = self._requests.get_nowait()
                except queue.Empty:
                    break
            if self._resolver.local.is_stale(seq):
                continue
            try:
                url = self._resolver.url_for(meta, self._image_path, wait=True, seq=seq)
            except Exception:
                log.exception("artwork resolution failed")
                url = None
            if self._resolver.local.is_stale(seq):
                continue
            self._submit(("art", (meta.get("title") or "", meta.get("artist") or ""), url))
