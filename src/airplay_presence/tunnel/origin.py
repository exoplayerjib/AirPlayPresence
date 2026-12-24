from __future__ import annotations

import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..artwork.sources import InMemoryLocalArtSource
from ..artwork.validation import read_idle_image
from ..constants import ART_SERVER_MAX_CONCURRENT, IDLE_ART_ROUTE

log = logging.getLogger("airplay-presence")


class ArtOriginServer:
    """Tunnel-facing localhost-only HTTP server exposing GET /art and /idle-art.

    Serves live AirPlay cover art directly from ``InMemoryLocalArtSource``
    (never exposing /config or /state to the public tunnel), with a hard
    concurrency cap returning 503 beyond ``ART_SERVER_MAX_CONCURRENT``.
    """

    def __init__(
        self,
        port: int,
        local_art: InMemoryLocalArtSource,
        idle_config=None,
    ) -> None:
        self.requested_port = port
        self._local_art = local_art
        self._idle_config = idle_config
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def server_port(self) -> int | None:
        if self._server is None:
            return None
        return int(self._server.server_address[1])

    def start(self) -> bool:
        local_art = self._local_art
        idle_config = self._idle_config
        slots = threading.BoundedSemaphore(ART_SERVER_MAX_CONCURRENT)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                log.debug("art server: " + format, *args)

            def _serve(self, data: bytes, mime: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                route = self.path.split("?", 1)[0]
                if route not in ("/art", IDLE_ART_ROUTE):
                    self.send_error(404)
                    return
                if not slots.acquire(blocking=False):
                    self.send_error(503)
                    return
                try:
                    if route == IDLE_ART_ROUTE:
                        image = None
                        if idle_config is not None:
                            image = read_idle_image(
                                idle_config.get().get("image"), idle_config.path.parent
                            )
                        if image is None:
                            self.send_error(404)
                            return
                        self._serve(image[0], image[1])
                        return
                    data = local_art.current_bytes()
                    if not data:
                        self.send_error(404)
                        return
                    self._serve(data, "image/jpeg")
                finally:
                    slots.release()

            def do_POST(self) -> None:
                self.send_error(404)

        try:
            server = ThreadingHTTPServer(("127.0.0.1", self.requested_port), Handler)
        except OSError as exc:
            log.warning("tunnel art server disabled: cannot bind port %d (%s)", self.requested_port, exc)
            return False
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, name="art-origin", daemon=True)
        self._thread.start()
        log.info("tunnel art server at http://127.0.0.1:%d/art", self.server_port)
        return True

    def shutdown(self) -> None:
        if self._server is not None:
            self._server.shutdown()

    def server_close(self) -> None:
        if self._server is not None:
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
