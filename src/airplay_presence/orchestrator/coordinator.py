from __future__ import annotations

import logging
import queue
import threading
import time

from ..artwork import (
    ArtWorker,
    ArtworkService,
    ImageUrlNonce,
    InMemoryLocalArtSource,
    idle_image_target,
    local_idle_image_tag,
)
from ..config import IdlePresenceConfig, PresenceConfig
from ..constants import (
    ART_NONCE_REFRESH,
    HEARTBEAT_QUIET,
    IDLE_ART_ROUTE,
    PAUSE_TIMEOUT,
    PROGRESS_WAIT,
    RESUME_THROTTLE,
    STATUS_DISPLAY_MAP,
)
from ..core.bus import EventBus
from ..core.clock import Clock, SystemClock
from ..core.events import (
    ArtworkResolved,
    ClientConnectionChanged,
    ConfigUpdated,
    CoverArtReceived,
    DiscordActivated,
    DomainEvent,
    PlaybackStateChanged,
    ProgressUpdated,
    TrackChanged,
    TunnelStateChanged,
)
from ..core.models import TrackMetadata
from ..playback import ProgressTracker, SessionStore
from ..presence import PresenceService, build_idle_payload, build_payload, slot_value

log = logging.getLogger("airplay-presence")

# How often the runner ticks, and how often while a track waits to be published
TICK_INTERVAL = 0.5
PENDING_TICK_INTERVAL = 0.1


def _identity(meta: dict) -> tuple[str, str, str]:
    return (meta.get("title") or "", meta.get("artist") or "", meta.get("album") or "")


class PresenceCoordinator:
    """Event-driven state machine coordinating AirPlay, artwork, tunnel, MPRIS, and Discord.

    Both ``handle_event()`` and ``tick()`` are synchronous and thread-free so
    multi-step lifecycle scenarios can be unit-tested deterministically with a
    ``FakeClock``.
    """

    def __init__(
        self,
        *,
        bridge: PresenceService,
        artwork: ArtworkService,
        local_art: InMemoryLocalArtSource,
        config: PresenceConfig,
        idle_config: IdlePresenceConfig,
        tunnel,
        state: SessionStore,
        progress: ProgressTracker,
        mpris=None,
        art_worker: ArtWorker | None = None,
        clock: Clock | None = None,
        debounce_delay: float = 0.0,
    ) -> None:
        self.bridge = bridge
        self.artwork = artwork
        self.local_art = local_art
        self.config = config
        self.idle_config = idle_config
        self.tunnel = tunnel
        self.state = state
        self.progress = progress
        self.mpris = mpris
        self.art_worker = art_worker
        self._clock: Clock = clock if clock is not None else SystemClock()
        self.debounce_delay = debounce_delay

        self._image_nonce = ImageUrlNonce(ART_NONCE_REFRESH, clock=self._clock)
        self._idle_image_nonce = ImageUrlNonce(ART_NONCE_REFRESH, clock=self._clock)

        self._last_identity: tuple[str, str, str] | None = None  # last track published
        self._pending_since: float | None = None  # new track not published yet
        self._audio_flowing: bool | None = None  # None: the receiver never said
        self._last_seen_position: float | None = None
        self._last_seen_seek = 0
        self._timer_pending = False
        self._current_meta: dict | None = None
        self._current_image: str | None = None
        self._active = False
        self._last_payload: dict | None = None
        self._last_track_event_at = 0.0
        self._rot_idx = 0
        self._last_rotation = self._clock.monotonic()
        self._last_tunnel_gen = artwork.tunnel_generation
        self._idle_since: float | None = None
        self._current_idle_reason: str | None = None
        self._idle_tunnel_gen = artwork.tunnel_generation
        self._idle_revision = idle_config.revision

    def startup(self) -> None:
        if self.idle_config.get().get("enabled"):
            self._publish_idle("idle")

    def _status_line_for(self, mapping: dict) -> str:
        order = mapping.get("status_rotation_order") or []
        if mapping.get("status_rotation") and order:
            return order[self._rot_idx % len(order)]
        return mapping.get("status_display") or "state"

    def _idle_image_url(self, cfg: dict) -> str | None:
        kind, path = idle_image_target(cfg.get("image"), self.idle_config.path.parent)
        if kind == "url":
            return self._idle_image_nonce.url_for(str(cfg.get("image") or "").strip())
        if kind == "asset":
            return str(cfg.get("image") or "").strip() or None
        if kind == "local" and path is not None and self.tunnel.ready and self.tunnel.url:
            tag = local_idle_image_tag(path)
            if tag is not None:
                return self._idle_image_nonce.url_for(f"{self.tunnel.url}{IDLE_ART_ROUTE}?h={tag}")
        return None

    def _publish_idle(
        self, reason: str, force: bool = False, throttle: float | None = RESUME_THROTTLE
    ) -> None:
        self._idle_revision = self.idle_config.revision
        cfg = self.idle_config.get()
        if not cfg.get("enabled"):
            if self._current_idle_reason is not None:
                log.info("custom presence disabled, clearing Discord presence")
            self._current_idle_reason = None
            self._idle_since = None
            self.state.set_idle_payload(None)
            self.state.set_mode("cleared")
            self.bridge.clear()
            return
        self.bridge.allow_ipc("custom presence enabled")
        if self._idle_since is None:
            self._idle_since = self._clock.time()
        payload = build_idle_payload(
            cfg, self._idle_image_url(cfg), self._idle_since, self.config.get()
        )
        previous = self._current_idle_reason
        self._current_idle_reason = reason
        self._idle_tunnel_gen = self.artwork.tunnel_generation
        self.state.set_idle_payload(payload)
        self.state.set_mode(f"fallback:{reason}", self._idle_since)
        self.state.set_status_line(str(cfg.get("status_display") or "name"))
        if previous != reason:
            log.info("discord: custom presence active (%s)", reason)
        else:
            log.debug("discord: custom presence refreshed (%s)", reason)
        if self.bridge.ipc_open:
            self.bridge.update(payload, throttle=throttle, force=force)

    @property
    def publish_pending(self) -> bool:
        """Is a new track waiting out the skip debounce before going to Discord?"""
        return self._pending_since is not None

    def _publish_if_due(self, waited: float) -> None:
        if waited < self.debounce_delay or self._current_meta is None:
            return
        if waited < PROGRESS_WAIT and self.progress.snapshot() is None:
            return
        self._pending_since = None
        # Skipping away and back leaves the same identity on Discord, but not its timer
        force = _identity(self._current_meta) == self._last_identity
        self._send_update(self._current_meta, force=force)

    def _track_changed(self, meta: dict) -> None:
        current = self._current_meta
        if current is not None and _identity(meta) == _identity(current):
            if self._pending_since is not None:
                if meta != current:
                    self._show_track(meta)
            elif not self._active and self._audio_flowing is False:
                self._current_meta = dict(meta)  # still paused, "playing" restores it
            else:
                self._send_update(meta)
            return
        self.artwork.begin_track()
        self.progress.begin_track()
        self._last_payload = None  # the old track's: nothing may re-send it from here on
        self._active = True
        if self.debounce_delay > 0:
            self._pending_since = self._clock.monotonic()
            self._show_track(meta)
        else:
            self._send_update(meta)

    def _request_art(self, meta: dict) -> None:
        if self.art_worker is not None:
            self.art_worker.request(meta)

    def _show_track(self, meta: dict) -> None:
        """Hand the track and any cover already at hand to the UIs and MPRIS."""
        self._last_tunnel_gen = self.artwork.tunnel_generation
        image_url = self.artwork.cached_url(meta)
        if image_url is None:
            image_url = self.artwork.try_local_url(meta)
        if image_url is None:
            self._request_art(meta)

        self.state.set_now_playing(meta, image_url)
        self._current_meta = dict(meta)
        self._current_image = image_url
        if self.mpris is not None:
            self.mpris.publish(meta, image_url, paused=False)

    def _send_update(
        self,
        meta: dict,
        throttle: float | None = None,
        force: bool = False,
    ) -> None:
        self._last_seen_position = None
        self._last_identity = _identity(meta)
        # A held track has not moved since its last print
        progress_snap = self.progress.snapshot(raw=not self._active)
        self._timer_pending = progress_snap is None
        self._show_track(meta)

        mapping = self.config.get()
        payload = build_payload(
            meta,
            self._image_nonce.url_for(self._current_image),
            progress_snap,
            mapping,
            now=self._clock.time(),
        )
        line = self._status_line_for(mapping)
        if mapping.get("status_rotation"):
            payload["status_display_type"] = STATUS_DISPLAY_MAP[line]
        self.state.set_status_line(line)
        log.info(
            "now playing: %s | %s | %s%s",
            meta.get("title"),
            meta.get("artist", "?"),
            meta.get("album", "?"),
            f" | {progress_snap[0]:.0f}s of {progress_snap[1]:.0f}s" if progress_snap else "",
        )
        if self.bridge.activated:
            self.bridge.update(payload, throttle=throttle, force=force)
            self._idle_since = None
            self._current_idle_reason = None
            self.state.set_mode("music")
            self.state.set_idle_payload(None)
        else:
            log.debug("discord: presence gated (waiting for tunnel/approval), payload staged")
            self._publish_idle("pre-tunnel")
        self._last_payload = payload
        self.state.set_payload(payload)
        self._last_seen_seek = self.progress.seek_seq
        self._active = True

    def _clear_presence(self, paused: bool) -> None:
        self._pending_since = None
        self.state.set_payload(None)
        if paused:
            self.state.set_paused()
            if self.mpris is not None:
                self.mpris.publish(self._current_meta, self._current_image, paused=True)
        else:
            self.state.set_idle()
            self._current_meta = None
            self._current_image = None
            if self.mpris is not None:
                self.mpris.publish(None, None, paused=False)
        self._last_identity = None
        self._active = False
        self._publish_idle("paused" if paused else "idle")

    def _end_session(self) -> None:
        self._audio_flowing = None
        if self._active or self._current_meta is not None:
            self._clear_presence(paused=False)
        self.progress.reset()
        self._last_seen_seek = self.progress.seek_seq

    def _resume(self) -> None:
        if self._current_meta is not None:
            log.info("playback resumed, restoring presence")
            self._send_update(self._current_meta, throttle=RESUME_THROTTLE)

    def _idle_config_changed(self) -> None:
        self._idle_revision = self.idle_config.revision
        if self._pending_since is not None:
            log.debug("custom presence saved; a track is about to replace it")
        elif self._current_idle_reason is not None:
            self._publish_idle(self._current_idle_reason, force=True)
        elif not self._active:
            self._publish_idle("idle", force=True)
        else:
            log.debug("custom presence saved; music presence stays live")

    def _apply_art(self, key: tuple[str, str], url: str | None) -> None:
        if not self._active or self._current_meta is None:
            return
        cur_key = (self._current_meta.get("title") or "", self._current_meta.get("artist") or "")
        if cur_key != key:
            return
        if not url or url == self._current_image:
            return
        self._current_image = url
        self.state.set_now_playing(self._current_meta, url)
        if self.mpris is not None:
            self.mpris.publish(self._current_meta, url, paused=False)
        if self._last_payload is None:
            return
        payload = dict(self._last_payload)
        payload["large_image"] = self._image_nonce.url_for(url)
        value = slot_value(self.config.get().get("large_text"), self._current_meta)
        if value:
            payload["large_text"] = value
        log.info("cover art attached: %s", url)
        if self.bridge.activated:
            self.bridge.update(payload, throttle=RESUME_THROTTLE, force=True)
        self._last_payload = payload
        self.state.set_payload(payload)

    def handle_event(self, event: DomainEvent) -> None:
        if isinstance(event, ProgressUpdated):
            self.progress.set(event.position, event.duration)
            return

        if isinstance(event, CoverArtReceived):
            accepted = self.local_art.update_bytes(event.data)
            # Claimed even while paused, or the next track would take it for its own
            if accepted and self._current_meta is not None:
                url = self.artwork.try_local_url(self._current_meta)
                if url:
                    key = (
                        self._current_meta.get("title") or "",
                        self._current_meta.get("artist") or "",
                    )
                    self._apply_art(key, url)
                else:
                    self._request_art(self._current_meta)
            return

        if isinstance(event, ArtworkResolved):
            self._apply_art(event.key, event.url)
            return

        if isinstance(event, TrackChanged):
            self._last_track_event_at = self._clock.monotonic()
            meta: TrackMetadata | None = event.metadata
            if meta is None or not meta.has_track:
                log.info("no track in metadata, clearing presence")
                self._clear_presence(paused=False)
                return
            self._track_changed(meta.to_dict())
            return

        if isinstance(event, PlaybackStateChanged):
            if event.state == "stopped":
                self._end_session()
            elif event.state == "paused":
                self._audio_flowing = False
                if self._active:
                    self._clear_presence(paused=True)
            elif event.state == "playing":
                self._audio_flowing = True
                self.progress.resume()
                if not self._active:
                    self._resume()
            elif event.state == "flushed":
                # Seeks and skips flush too; a real pause is followed by "paused"
                log.debug("audio flushed (seek, skip or pause)")
            return

        if isinstance(event, ClientConnectionChanged):
            if not event.connected:
                self._end_session()
            return

        if isinstance(event, TunnelStateChanged):
            self._handle_tunnel_change()
            return

        if isinstance(event, DiscordActivated):
            if self._pending_since is not None:
                return  # goes out through the open gate when its wait is over
            playing = self._active or (
                self._audio_flowing is not False
                and self.progress.snapshot(max_age=PAUSE_TIMEOUT, raw=True) is not None
            )
            if playing and self._current_meta is not None:
                self._send_update(self._current_meta, throttle=RESUME_THROTTLE)
            else:
                log.debug("discord: gate opened while idle/paused, not publishing")
                if self._current_idle_reason is not None:
                    self._publish_idle(self._current_idle_reason, force=True)
            return

        if isinstance(event, ConfigUpdated):
            if event.kind == "idle":
                if self.idle_config.revision != self._idle_revision:
                    self._idle_config_changed()
            elif self._pending_since is not None:
                log.debug("%s settings saved; the waiting track will use them", event.kind)
            elif event.kind == "presence":
                if self._active and self._current_meta is not None:
                    self._send_update(self._current_meta, throttle=RESUME_THROTTLE)
            elif event.kind == "buttons":
                if self._active and self._current_meta is not None:
                    self._send_update(self._current_meta, throttle=RESUME_THROTTLE, force=True)
                elif self._current_idle_reason is not None:
                    self._publish_idle(self._current_idle_reason, force=True)
                else:
                    log.debug("custom buttons saved; nothing is showing on Discord")

    def _handle_tunnel_change(self) -> None:
        if (
            self._active
            and self._current_meta is not None
            and self.artwork.tunnel_generation != self._last_tunnel_gen
        ):
            self._last_tunnel_gen = self.artwork.tunnel_generation
            log.debug("tunnel endpoint changed (gen %s), refreshing cover art", self._last_tunnel_gen)
            image_url = self.artwork.cached_url(self._current_meta)
            if image_url is None:
                self._request_art(self._current_meta)
            else:
                key = (
                    self._current_meta.get("title") or "",
                    self._current_meta.get("artist") or "",
                )
                self._apply_art(key, image_url)
        elif (
            self._current_idle_reason is not None
            and self.artwork.tunnel_generation != self._idle_tunnel_gen
        ):
            self._idle_tunnel_gen = self.artwork.tunnel_generation
            log.debug(
                "tunnel endpoint changed (gen %s), refreshing custom presence",
                self._idle_tunnel_gen,
            )
            self._publish_idle(self._current_idle_reason)

    def tick(self) -> None:
        self.idle_config.reload_if_changed()
        # Compared by revision: an open TUI or web page may have reloaded the file first
        if self.idle_config.revision != self._idle_revision:
            self._idle_config_changed()

        nowm = self._clock.monotonic()
        if self._active and self.progress.stale(
            PAUSE_TIMEOUT, audio_stopped=self._audio_flowing is False
        ):
            log.info("playback paused or stream ended, clearing presence")
            self._clear_presence(paused=True)
        elif self._pending_since is not None:
            self._publish_if_due(nowm - self._pending_since)
        elif not self._active:
            snap = self.progress.snapshot(max_age=PAUSE_TIMEOUT, raw=True)
            if snap is not None:
                if (
                    self._last_seen_position is not None
                    and abs(snap[0] - self._last_seen_position) >= 0.5
                    and self._current_meta is not None
                ):
                    self._resume()
                else:
                    self._last_seen_position = snap[0]
        elif self.progress.seek_seq != self._last_seen_seek:
            self._last_seen_seek = self.progress.seek_seq
            if self._current_meta is not None:
                log.info("track seek detected, updating presence timer")
                self._send_update(self._current_meta, throttle=RESUME_THROTTLE, force=True)
        elif (
            self._active
            and self._current_meta is not None
            and self.artwork.tunnel_generation != self._last_tunnel_gen
        ):
            self._handle_tunnel_change()
        elif (
            self._current_idle_reason is not None
            and self.artwork.tunnel_generation != self._idle_tunnel_gen
        ):
            self._handle_tunnel_change()
        elif (
            self._last_payload is not None
            and self.bridge.activated
            and self.bridge.idle_for() >= self.bridge.min_interval
            and nowm - self._last_track_event_at >= HEARTBEAT_QUIET
        ):
            payload = dict(self._last_payload)
            mapping = self.config.get()
            if self._current_meta is not None:
                image_url = self.artwork.cached_url(self._current_meta)
                if image_url != self._current_image:
                    self._current_image = image_url
                    if self.mpris is not None:
                        self.mpris.publish(self._current_meta, image_url, paused=False)
                if image_url:
                    payload["large_image"] = self._image_nonce.url_for(image_url)
                    value = slot_value(mapping.get("large_text"), self._current_meta)
                    if value:
                        payload["large_text"] = value
                    else:
                        payload.pop("large_text", None)
                else:
                    payload.pop("large_image", None)
                    payload.pop("large_text", None)
                    self._request_art(self._current_meta)
            if mapping.get("status_rotation"):
                order = mapping.get("status_rotation_order") or []
                if len(order) > 1 and nowm - self._last_rotation >= mapping.get(
                    "status_rotation_interval", 30
                ):
                    self._rot_idx = (self._rot_idx + 1) % len(order)
                    self._last_rotation = nowm
                    log.info("member-list line rotated to %s", order[self._rot_idx])
                line = self._status_line_for(mapping)
                payload["status_display_type"] = STATUS_DISPLAY_MAP[line]
                self.state.set_status_line(line)
            self.bridge.update(payload, force=True)
        elif self._timer_pending:
            if self.progress.snapshot() is not None and self._current_meta is not None:
                log.info("track progress arrived, refreshing presence timer")
                self._send_update(self._current_meta, throttle=RESUME_THROTTLE)

        # Custom-presence keep-alive runs independently of the idle/paused branch above
        if (
            self._current_idle_reason is not None
            and self.bridge.ipc_open
            and self.bridge.idle_for() >= self.bridge.min_interval
            and nowm - self._last_track_event_at >= HEARTBEAT_QUIET
        ):
            self._publish_idle(self._current_idle_reason, force=True, throttle=None)


class CoordinatorRunner:
    """Thin daemon thread driving ``PresenceCoordinator`` from an ``EventBus`` queue."""

    def __init__(
        self,
        coordinator: PresenceCoordinator,
        bus: EventBus,
        stop_event: threading.Event,
    ) -> None:
        self.coordinator = coordinator
        self.bus = bus
        self.stop_event = stop_event
        self._queue: queue.Queue[DomainEvent] = bus.add_queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="coordinator", daemon=True)
        self._thread.start()

    def join(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self.bus.remove_queue(self._queue)

    def _run(self) -> None:
        self.coordinator.startup()
        last_tick = time.monotonic()
        while not self.stop_event.is_set():
            pending = self.coordinator.publish_pending
            next_tick = last_tick + (PENDING_TICK_INTERVAL if pending else TICK_INTERVAL)
            try:
                self._handle(self._queue.get(timeout=max(0.0, next_tick - time.monotonic())))
                # Only what is queued by now, so a steady stream cannot hold back the tick
                for _ in range(self._queue.qsize()):
                    self._handle(self._queue.get_nowait())
            except queue.Empty:
                pass
            if time.monotonic() < next_tick:
                continue
            try:
                self.coordinator.tick()
            except Exception:
                log.exception("coordinator tick failed")
            last_tick = time.monotonic()
        self.coordinator.bridge.close()

    def _handle(self, event: DomainEvent) -> None:
        try:
            self.coordinator.handle_event(event)
        except Exception:
            log.exception("coordinator failed handling %s", type(event).__name__)
