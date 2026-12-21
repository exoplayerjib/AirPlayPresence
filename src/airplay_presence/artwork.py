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

_IDLE_IMAGE_CACHE: dict[str, tuple[tuple[int, int], bool]] = {}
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


def local_idle_image_ok(path: Path) -> bool:
    """Cheap, stamp-cached validity check for the worker's heartbeat path."""
    try:
        stat = path.stat()
    except OSError:
        return False
    stamp = (stat.st_size, stat.st_mtime_ns)
    cached = _IDLE_IMAGE_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    ok = False
    if 0 < stat.st_size <= IDLE_IMAGE_MAX_BYTES:
        try:
            with path.open("rb") as handle:
                ok = detect_image_mime(handle.read(16)) is not None
        except OSError:
            ok = False
    _IDLE_IMAGE_CACHE[str(path)] = (stamp, ok)
    return ok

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


def wait_valid_art(path: Path, timeout: float = ART_SETTLE_TIMEOUT, accept=None) -> bytes | None:
    deadline = time.monotonic() + timeout
    while True:
        data = read_valid_art(path, accept)
        if data is not None:
            return data
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


class LocalArtSource:
    """Resolves the local -ca cover file into a public URL via the tunnel.

    No upload ever happens: Discord fetches the exact bytes uxplay wrote,
    through Cloudflare. Failures are always "no-file" class (tunnel not
    ready / file absent/placeholder/stale) — the next heartbeat retries,
    there is no server to rate-limit us."""

    def __init__(self, tunnel, image_path: Path):
        self.tunnel = tunnel
        self._image_path = image_path
        # digest -> album (or title) of the track the art was first accepted
        # for: uxplay leaves the previous track's cover in place until the new
        # one arrives, and that stale image must not serve the new track
        self._owners: dict[str, str] = {}
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    def _accepts(self, data: bytes, owner: str) -> bool:
        with self._lock:
            known = self._owners.get(hashlib.sha256(data).hexdigest())
        return known is None or known == owner

    def url_for(self, wait: bool = True, owner: str | None = None) -> str | None:
        url = self.tunnel.url
        if not self.tunnel.enabled:
            self.last_failure_kind = "disabled"
            return None
        if url is None:
            self.last_failure_kind = "no-file"
            return None
        accept = None if owner is None else (lambda data: self._accepts(data, owner))
        data = (
            wait_valid_art(self._image_path, accept=accept)
            if wait
            else read_valid_art(self._image_path, accept=accept)
        )
        if data is None:
            self.last_failure_kind = "no-file"
            return None
        if owner is not None:
            with self._lock:
                self._owners.setdefault(hashlib.sha256(data).hexdigest(), owner)
        self.last_failure_kind = None
        return f"{url}/art"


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
    Cached URLs carry the tunnel generation, so a cloudflared restart
    invalidates them instead of leaving Discord with a dead tunnel host.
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
        self._cache: dict[tuple[str, str], tuple[str, float, int]] = {}
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    def _cached(self, key: tuple[str, str], now: float) -> str | None:
        with self._lock:
            cached = self._cache.get(key)
        if (
            cached
            and now - cached[1] < ART_TTL
            and cached[2] == self.local.tunnel.generation
        ):
            return cached[0]
        return None

    def cached_url(self, meta: dict) -> str | None:
        """Cache-only lookup for the worker loop: no file reads, no network —
        safe to call any time; the art thread owns blocking resolution."""
        key = (meta.get("title") or "", meta.get("artist") or "")
        return self._cached(key, time.monotonic())

    @property
    def tunnel_generation(self) -> int:
        """Current tunnel endpoint generation: bumped on every public-URL
        change (ready / lost / restart), constant while the tunnel is
        disabled. The worker watches it so an endpoint change refreshes art
        immediately instead of waiting for the next heartbeat."""
        return self.local.tunnel.generation

    def url_for(self, meta: dict, image_path: Path, wait: bool = True) -> str | None:
        title = meta.get("title") or ""
        artist = meta.get("artist") or ""
        key = (title, artist)
        now = time.monotonic()
        cached = self._cached(key, now)
        if cached:
            self.last_failure_kind = None
            return cached
        # uxplay keeps the previous track's cover in the -ca file until the
        # new one arrives; a cover first accepted for another album is stale
        # and must not be served under this track
        owner = (meta.get("album") or title).strip().lower()
        url = self.local.url_for(wait=wait, owner=owner)
        if not url and self.itunes:
            url = self._lookup_itunes(title, artist)
        if not url and self.deezer is not None:
            url = self.deezer.lookup(title, artist)
        if url:
            with self._lock:
                self._cache[key] = (url, time.monotonic(), self.local.tunnel.generation)
            self.last_failure_kind = None
            return url
        self.last_failure_kind = self.local.last_failure_kind or "no-file"
        return None

    def cache_info(self) -> list[tuple[str, float]]:
        now = time.monotonic()
        with self._lock:
            return [(f"{k[0][:20]}|{k[1][:20]}", now - t) for k, (_, t, _) in self._cache.items()]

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
        with self._lock:
            items = list(self._cache.items())
        rows: list[dict] = []
        for (title, artist), (url, cached_at, cached_gen) in items:
            age = now - cached_at
            rows.append(
                {
                    "title": title or "-",
                    "artist": artist or "-",
                    "url": url,
                    "source": self.source_of(url),
                    "age": max(0.0, age),
                    "ttl_left": max(0.0, ART_TTL - age),
                    "generation": cached_gen,
                    "current": cached_gen == generation and age < ART_TTL,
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
        self._requests: "queue.Queue[dict]" = queue.Queue()
        self._thread: threading.Thread | None = None

    def request(self, meta: dict) -> None:
        self._requests.put(dict(meta))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="artwork", daemon=True)
        self._thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                meta = self._requests.get(timeout=0.5)
            except queue.Empty:
                continue
            # drain to the newest request: only the latest track matters
            while True:
                try:
                    meta = self._requests.get_nowait()
                except queue.Empty:
                    break
            try:
                url = self._resolver.url_for(meta, self._image_path, wait=True)
            except Exception:
                log.exception("artwork resolution failed")
                url = None
            self._submit(("art", (meta.get("title") or "", meta.get("artist") or ""), url))
