"""Cloudflare quick-tunnel management: spawn cloudflared, scrape its URL.

Discord only ever talks to Cloudflare's edge, never to this machine — the
quick tunnel fronts a tiny localhost server that serves nothing but the
local cover file (webui.make_art_server). No account, no domain, no IP
exposure. cloudflared is supervised: it restarts on death with backoff,
and every restart produces a new trycloudflare.com URL, which bumps a
generation counter so the resolver drops cached links (a cached old-tunnel
URL would return a Cloudflare 530 error page, not art).
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import urllib.error
import urllib.request

from .constants import (
    TUNNEL_PROBE_INTERVAL,
    TUNNEL_PROBE_TIMEOUT,
    TUNNEL_RESTART_BACKOFF,
    TUNNEL_URL_RE,
    TUNNEL_URL_SCRAPE_TIMEOUT,
)

log = logging.getLogger("airplay-presence")


class CloudflareTunnel:
    """Owns the cloudflared child process and its current public URL.

    readiness: `url` stays None until a probe through the tunnel returns
    ANY answer from our origin server (even a 404 proves routing works;
    a Cloudflare 5xx error page means the tunnel isn't established yet).
    """

    def __init__(self, port: int, enabled: bool = True) -> None:
        self.port = port
        self.enabled = enabled
        self.url: str | None = None
        self.generation = 0
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._status = "disabled" if not enabled else "starting"

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    def start(self) -> None:
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._run, name="cloudflared", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._kill_proc()
        if self._thread is not None:
            self._thread.join(timeout=5)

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
        with self._lock:
            if url != self.url:
                # any tunnel endpoint change (including losing it) invalidates
                # resolver-cached URLs — a dead tunnel host must not be sent
                self.generation += 1
            self.url = url
            self._status = status

    def _spawn(self) -> bool:
        try:
            proc = subprocess.Popen(
                [
                    "cloudflared", "tunnel",
                    "--no-autoupdate",
                    "--url", f"http://127.0.0.1:{self.port}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError:
            log.warning(
                "cloudflared not found on PATH; local cover art will not be served to Discord "
                "(install cloudflared, or rely on the iTunes/Spotify/Deezer search sources)"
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
        # cloudflared logs the quick-tunnel URL to stderr, usually within a
        # second or two; scan lines until the URL shows up or the deadline
        # passes. Read on a helper so a silent child can't hang us forever.
        deadline = time.monotonic() + TUNNEL_URL_SCRAPE_TIMEOUT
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
                    # keep draining after the URL: a full stderr pipe would
                    # block cloudflared itself
            except (OSError, ValueError):
                return

        threading.Thread(target=scan, name="cloudflared-scan", daemon=True).start()
        found_event.wait(timeout=max(0.1, deadline - time.monotonic()))
        if found[0] is not None:
            self._probe_loop(found[0])
            return True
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
            if self._probe(url):
                self._set(url, "ready")
                log.info("tunnel ready: %s/art serves local cover art to Discord", url)
                return
            self._stop.wait(TUNNEL_PROBE_INTERVAL)

    @staticmethod
    def _probe(url: str) -> bool:
        request = urllib.request.Request(
            f"{url}/art",
            headers={"User-Agent": "airplay-presence/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=TUNNEL_PROBE_TIMEOUT):
                return True
        except urllib.error.HTTPError as exc:
            # any answer that is NOT a Cloudflare edge error means the
            # request reached our origin (404 = no cover file yet: fine)
            return exc.code < 500
        except OSError:
            return False

    def _run(self) -> None:
        backoff = TUNNEL_RESTART_BACKOFF
        while not self._stop.is_set():
            spawned = self._spawn()
            if not spawned and self.status == "cloudflared not found":
                return  # nothing to supervise; searches-only art for this run
            proc = self._proc
            if proc is None:
                self._stop.wait(backoff)
                continue
            # supervise: block until the child dies or we are stopping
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
