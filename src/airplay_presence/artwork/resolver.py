from __future__ import annotations

import logging
import queue
import threading
import urllib.parse
from pathlib import Path

from ..constants import ART_TTL
from ..core.clock import Clock, SystemClock
from .sources import DeezerArtSource, ITunesArtSource, InMemoryLocalArtSource

log = logging.getLogger("airplay-presence")


class ArtworkService:
    """Resolves cover art per track: local (tunnel) -> iTunes -> Deezer."""

    def __init__(
        self,
        local: InMemoryLocalArtSource,
        itunes: bool | ITunesArtSource = False,
        deezer: DeezerArtSource | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.local = local
        if isinstance(itunes, ITunesArtSource):
            self._itunes: ITunesArtSource | None = itunes
            self.itunes = True
        elif itunes:
            self._itunes = ITunesArtSource()
            self.itunes = True
        else:
            self._itunes = None
            self.itunes = False
        self.deezer = deezer
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._cache: dict[tuple[str, str], tuple[str, float, int, str | None]] = {}
        self._lock = threading.Lock()
        self.last_failure_kind: str | None = None

    def begin_track(self) -> int:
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
        key = (meta.get("title") or "", meta.get("artist") or "")
        return self._cached(key, self._clock.monotonic())

    def try_local_url(self, meta: dict) -> str | None:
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
            self._cache[key] = (url, self._clock.monotonic(), gen, digest)
        self.last_failure_kind = None
        return url

    @property
    def tunnel_generation(self) -> int:
        return self.local.tunnel.generation

    def url_for(
        self,
        meta: dict,
        image_path: Path | None = None,
        wait: bool = True,
        seq: int | None = None,
    ) -> str | None:
        del image_path  # retained for protocol compatibility
        title = meta.get("title") or ""
        artist = meta.get("artist") or ""
        key = (title, artist)
        now = self._clock.monotonic()
        cached = self._cached(key, now)
        if cached:
            self.last_failure_kind = None
            return cached
        if seq is not None and self.local.is_stale(seq):
            return None
        owner = (meta.get("album") or title).strip().lower()
        resolved = self.local.url_and_digest(wait=wait, owner=owner, seq=seq)
        local_digest: str | None = None
        gen = self.local.tunnel.generation
        url: str | None = None
        if resolved is not None:
            url, local_digest, gen = resolved
        if seq is not None and self.local.is_stale(seq):
            return None
        if not url and self._itunes is not None:
            url = self._itunes.lookup(title, artist)
        if not url and self.deezer is not None:
            url = self.deezer.lookup(title, artist)
        if seq is not None and self.local.is_stale(seq):
            return None
        if url:
            if local_digest is None:
                self.local.clear_current(seq=seq)
            with self._lock:
                self._cache[key] = (url, self._clock.monotonic(), gen, local_digest)
            self.last_failure_kind = None
            return url
        self.last_failure_kind = self.local.last_failure_kind or "no-file"
        return None

    def cache_info(self) -> list[tuple[str, float]]:
        now = self._clock.monotonic()
        with self._lock:
            return [(f"{k[0][:20]}|{k[1][:20]}", now - t) for k, (_, t, _, _) in self._cache.items()]

    def source_of(self, url: str | None) -> str:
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
        now = self._clock.monotonic()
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


class ArtWorker:
    """Dedicated thread for blocking cover-art resolution."""

    def __init__(
        self,
        resolver: ArtworkService,
        submit,
        stop_event: threading.Event,
    ) -> None:
        self._resolver = resolver
        self._submit = submit
        self._stop_event = stop_event
        self._requests: queue.Queue[tuple[dict, int]] = queue.Queue()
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
            while True:
                try:
                    meta, seq = self._requests.get_nowait()
                except queue.Empty:
                    break
            if self._resolver.local.is_stale(seq):
                continue
            try:
                url = self._resolver.url_for(meta, wait=True, seq=seq)
            except Exception:
                log.exception("artwork resolution failed")
                url = None
            if self._resolver.local.is_stale(seq):
                continue
            self._submit((meta.get("title") or "", meta.get("artist") or ""), url)
