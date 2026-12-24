from __future__ import annotations

import io
import threading
import urllib.error
import urllib.request

from airplay_presence.artwork import InMemoryLocalArtSource
from airplay_presence.config import IdlePresenceConfig
from airplay_presence.tunnel import ArtOriginServer, TunnelService
from tests.fakes import FakeClock, FakeTunnel, make_jpeg


class _FakeProc:
    def __init__(self, stderr_lines: list[str], exit_code: int | None = None) -> None:
        self.stderr = io.StringIO("".join(stderr_lines))
        self.returncode = exit_code
        self._terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self._terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def test_tunnel_service_missing_binary_and_unavailable():
    def missing(_port):
        raise FileNotFoundError("cloudflared")

    tun = TunnelService(port=8081, enabled=True, spawn_fn=missing)
    assert tun._spawn() is False
    assert tun.status == "cloudflared not found"
    assert tun.ready is False

    tun2 = TunnelService(port=8081, enabled=True)
    tun2.mark_unavailable("art server failed")
    assert tun2.status == "art server failed"
    assert tun2.generation == 0  # url stayed None


def test_tunnel_service_scrapes_url_probes_and_fires_on_ready():
    ready_called = threading.Event()
    tun = TunnelService(
        port=8081,
        enabled=True,
        on_ready=ready_called.set,
        spawn_fn=lambda _p: _FakeProc(["info INF + https://abc-123.trycloudflare.com\n"]),
        probe_fn=lambda url: url == "https://abc-123.trycloudflare.com",
        clock=FakeClock(),
    )
    assert tun._spawn() is True
    assert tun.ready is True
    assert tun.url == "https://abc-123.trycloudflare.com"
    assert tun.generation == 1
    assert ready_called.is_set()


def test_tunnel_service_instant_exit_reports_status():
    tun = TunnelService(
        port=8081,
        enabled=True,
        spawn_fn=lambda _p: _FakeProc([], exit_code=1),
        clock=FakeClock(),
    )
    assert tun._spawn() is False
    assert tun.status == "cloudflared exited"
    assert tun.ready is False


def test_art_origin_server_serves_art_idle_art_and_404(tmp_path):
    tunnel = FakeTunnel(url="https://demo.trycloudflare.com")
    local_art = InMemoryLocalArtSource(tunnel)
    idle_cfg = IdlePresenceConfig(tmp_path / "idle-presence.conf")
    idle_img = tmp_path / "idle.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    idle_img.write_bytes(png_bytes)
    idle_cfg.set({"image": "idle.png"})

    origin = ArtOriginServer(port=0, local_art=local_art, idle_config=idle_cfg)
    assert origin.start() is True
    base = f"http://127.0.0.1:{origin.server_port}"
    try:
        # No cover art yet -> 404
        try:
            urllib.request.urlopen(f"{base}/art", timeout=5)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404

        # Live cover bytes served from memory
        jpeg = make_jpeg()
        local_art.update_bytes(jpeg)
        with urllib.request.urlopen(f"{base}/art?h=abc", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/jpeg"
            assert resp.read() == jpeg

        # Local idle image served on /idle-art
        with urllib.request.urlopen(f"{base}/idle-art?h=xyz", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/png"
            assert resp.read() == png_bytes

        # Unknown route -> 404
        try:
            urllib.request.urlopen(f"{base}/config", timeout=5)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        origin.shutdown()
        origin.server_close()
