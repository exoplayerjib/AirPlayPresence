from __future__ import annotations

import logging
import subprocess
import threading
import urllib.error
import urllib.request
from typing import Callable

from ..constants import (
    TUNNEL_PROBE_INTERVAL,
    TUNNEL_PROBE_TIMEOUT,
    TUNNEL_RESTART_BACKOFF,
    TUNNEL_URL_RE,
    TUNNEL_URL_SCRAPE_TIMEOUT,
)
from ..core.bus import EventBus
from ..core.clock import Clock, SystemClock
from ..core.events import TunnelStateChanged
from ..core.models import TunnelSnapshot

log = logging.getLogger("airplay-presence")


def _default_spawn(port: int) -> subprocess.Popen:
    return subprocess.Popen(
        [
            "cloudflared",
            "tunnel",
            "--no-autoupdate",
            "--url",
            f"http://127.0.0.1:{port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _default_probe(url: str) -> bool:
    request = urllib.request.Request(
        f"{url}/art",
        headers={"User-Agent": "airplay-presence/2.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TUNNEL_PROBE_TIMEOUT):
            return True
    except urllib.error.HTTPError as exc:
        # Any non-5xx answer proves routing reached our origin (404 = no cover yet)
        return exc.code < 500
    except OSError:
        return False


class TunnelService:
    """Owns the ``cloudflared`` child process, URL scraping, and readiness probing."""

    def __init__(
        self,
        port: int,
        enabled: bool = True,
        on_ready: Callable[[], None] | None = None,
        bus: EventBus | None = None,
        spawn_fn: Callable[[int], subprocess.Popen] | None = None,
        probe_fn: Callable[[str], bool] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.port = port
        self.enabled = enabled
        self.url: str | None = None
        self.generation = 0
        self._proc = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._status = "disabled" if not enabled else "starting"
        self._on_ready = on_ready
        self._bus = bus
        self._spawn_fn = spawn_fn if spawn_fn is not None else _default_spawn
        self._probe_fn = probe_fn if probe_fn is not None else _default_probe
        self._clock: Clock = clock if clock is not None else SystemClock()

    def set_on_ready(self, callback: Callable[[], None] | None) -> None:
        self._on_ready = callback

    def mark_unavailable(self, status: str) -> None:
        log.warning("cover-art tunnel unavailable: %s", status)
        self._set(None, status)

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def ready(self) -> bool:
        with self._lock:
            return self._status == "ready" and self.url is not None

    def typed_snapshot(self) -> TunnelSnapshot:
        with self._lock:
            return TunnelSnapshot(
                enabled=self.enabled,
                status=self._status,
                url=self.url,
                generation=self.generation,
                ready=self._status == "ready" and self.url is not None,
                port=self.port,
            )

    def snapshot(self) -> dict:
        return self.typed_snapshot().to_dict()

    def start(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cloudflared", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._kill_proc()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _kill_proc(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _set(self, url: str | None, status: str) -> None:
        became_ready = False
        with self._lock:
            if url != self.url:
                self.generation += 1
            if status == "ready" and url is not None and self._status != "ready":
                became_ready = True
            self.url = url
            self._status = status
            snap = TunnelSnapshot(
                enabled=self.enabled,
                status=self._status,
                url=self.url,
                generation=self.generation,
                ready=self._status == "ready" and self.url is not None,
                port=self.port,
            )
        if self._bus is not None:
            self._bus.publish(TunnelStateChanged(snapshot=snap))
        if became_ready and self._on_ready is not None:
            try:
                self._on_ready()
            except Exception:
                log.exception("tunnel ready callback failed")

    def _spawn(self) -> bool:
        try:
            proc = self._spawn_fn(self.port)
        except FileNotFoundError:
            log.warning(
                "cloudflared not found on PATH; local cover art will not be served to Discord "
                "(install cloudflared, or rely on the iTunes/Deezer search sources)"
            )
            self._set(None, "cloudflared not found")
            return False
        except OSError as exc:
            log.warning("cannot spawn cloudflared: %s", exc)
            self._set(None, "spawn failed")
            return False
        with self._lock:
            self._proc = proc
        self._set(None, "starting")

        deadline = self._clock.monotonic() + TUNNEL_URL_SCRAPE_TIMEOUT
        found: list[str | None] = [None]
        found_event = threading.Event()

        def scan() -> None:
            try:
                for line in proc.stderr:
                    if found[0] is None:
                        match = TUNNEL_URL_RE.search(line)
                        if match:
                            found[0] = match.group(0).rstrip(".")
                            found_event.set()
            except (OSError, ValueError):
                return

        threading.Thread(target=scan, name="cloudflared-scan", daemon=True).start()
        while self._clock.monotonic() < deadline and not self._stop.is_set():
            if found_event.wait(timeout=0.25):
                break
            if proc.poll() is not None:
                break
        if found[0] is not None:
            self._probe_loop(found[0])
            return True
        if proc.poll() is not None:
            log.warning("cloudflared exited (code %s) before reporting a tunnel URL", proc.returncode)
            self._set(None, "cloudflared exited")
        else:
            log.warning("cloudflared did not report a tunnel URL within %gs", TUNNEL_URL_SCRAPE_TIMEOUT)
            self._set(None, "no url")
        self._kill_proc()
        return False

    def _probe_loop(self, url: str) -> None:
        self._set(None, "probing")
        log.info("tunnel address: %s (waiting for it to become reachable)", url)
        while not self._stop.is_set():
            if self._proc is not None and self._proc.poll() is not None:
                log.warning("cloudflared exited (code %s) before the tunnel became ready", self._proc.returncode)
                return
            if self._probe_fn(url):
                self._set(url, "ready")
                log.info("tunnel ready: %s/art serves local cover art to Discord", url)
                return
            self._stop.wait(TUNNEL_PROBE_INTERVAL)

    def _run(self) -> None:
        backoff = TUNNEL_RESTART_BACKOFF
        while not self._stop.is_set():
            spawned = self._spawn()
            if not spawned and self.status == "cloudflared not found":
                return
            proc = self._proc
            if proc is None:
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = TUNNEL_RESTART_BACKOFF
            while not self._stop.is_set():
                if proc.poll() is not None:
                    break
                self._stop.wait(0.5)
            if self._stop.is_set():
                return
            self._set(None, "restarting")
            log.warning("cloudflared exited (code %s); restarting in %gs", proc.returncode, backoff)
            self._kill_proc()
            self._stop.wait(backoff)
