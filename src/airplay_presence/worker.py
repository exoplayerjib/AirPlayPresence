from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler

from .artwork import (
    ArtworkResolver, ArtWorker, ImageUrlNonce, idle_image_target, local_idle_image_tag,
)
from .config import IdlePresenceConfig, PresenceConfig
from .constants import (
    ART_NONCE_REFRESH, HEARTBEAT_QUIET, IDLE_ART_ROUTE, PAUSE_TIMEOUT, PROGRESS_WAIT,
    RESUME_THROTTLE, SEEK_BASE_MAX_AGE, STATUS_DISPLAY_MAP,
)
from .mpris import MprisServer
from .presence import PresenceBridge, build_idle_payload, build_payload, slot_value
from .state import AppState, ProgressState
from .utils import parse_metadata
from .uxplay import new_track_signature


log = logging.getLogger("airplay-presence")

class Debouncer:
    def __init__(self, delay: float, submit):
        self.delay = delay
        self.submit = submit
        self.last_schedule = 0.0
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def schedule(self, job: str) -> None:
        with self._lock:
            self.last_schedule = time.monotonic()
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self.submit, args=(job,))
            self._timer.daemon = True
            self._timer.start()

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class MetaFileHandler(FileSystemEventHandler):
    def __init__(self, filename: str, debouncer: Debouncer):
        self.filename = filename
        self.debouncer = debouncer

    def _matches(self, path: str) -> bool:
        return Path(path).name == self.filename

    def on_modified(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self.debouncer.schedule("update")

    def on_created(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self.debouncer.schedule("update")

    def on_moved(self, event) -> None:
        if event.is_directory:
            return
        if self._matches(event.dest_path):
            self.debouncer.schedule("update")
        elif self._matches(event.src_path):
            self.debouncer.schedule("clear")

    def on_deleted(self, event) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self.debouncer.schedule("clear")

def wait_for_progress(
    progress: ProgressState,
    changed_at: float | None,
    prior: tuple[float, float] | None,
) -> tuple[float, float] | None:
    if changed_at is None:
        return progress.snapshot()
    # short grace wait: the new track's first progress print usually lands
    # within ~1s of the metadata event (the \r-trap holds the old track's
    # final print until the next stdout byte). If it hasn't arrived by the
    # deadline, publish timer-less — the idle tick's timer_pending branch
    # attaches the timer when it lands; the worker never blocks longer.
    deadline = time.monotonic() + PROGRESS_WAIT
    while time.monotonic() < deadline:
        cur = progress.snapshot(min_at=changed_at, raw=True)
        if cur is not None and new_track_signature(cur, prior):
            return progress.snapshot(min_at=changed_at)
        time.sleep(0.2)
    return None

def run_worker(
    meta_path: Path,
    bridge: PresenceBridge,
    artwork: ArtworkResolver,
    config: PresenceConfig,
    idle_config: IdlePresenceConfig,
    tunnel,
    jobs: "queue.Queue[str | tuple]",
    stop_event: threading.Event,
    state: AppState,
    progress: ProgressState,
    mpris: "MprisServer | None",
    debouncer: Debouncer,
    art_worker: ArtWorker,
) -> None:
    image_nonce = ImageUrlNonce(ART_NONCE_REFRESH)
    idle_image_nonce = ImageUrlNonce(ART_NONCE_REFRESH)

    def identity_of(meta: dict) -> tuple[str, str, str]:
        return (meta.get("title") or "", meta.get("artist") or "", meta.get("album") or "")

    def idle_image_url(cfg: dict) -> str | None:
        """Resolve the configured image to the value Discord should receive."""
        kind, path = idle_image_target(cfg.get("image"), idle_config.path.parent)
        if kind == "url":
            return idle_image_nonce.url_for(str(cfg.get("image") or "").strip())
        if kind == "asset":
            return str(cfg.get("image") or "").strip() or None
        if kind == "local" and path is not None:
            # local files ride the same tunnel as cover art; nothing is
            # served before the endpoint is actually reachable
            if tunnel.ready and tunnel.url:
                tag = local_idle_image_tag(path)
                if tag is not None:
                    return idle_image_nonce.url_for(f"{tunnel.url}{IDLE_ART_ROUTE}?h={tag}")
        return None

    def publish_idle(reason: str, force: bool = False, throttle: float | None = RESUME_THROTTLE) -> None:
        """Show the custom presence (or clear Discord when it is disabled)."""
        nonlocal current_idle_reason, idle_since, idle_tunnel_gen
        cfg = idle_config.get()
        if not cfg.get("enabled"):
            if current_idle_reason is not None:
                log.info("custom presence disabled, clearing Discord presence")
            current_idle_reason = None
            idle_since = None
            state.set_idle_payload(None)
            state.set_mode("cleared")
            bridge.clear()
            return
        bridge.allow_ipc("custom presence enabled")
        if idle_since is None:
            idle_since = time.time()
        payload = build_idle_payload(
            cfg, idle_image_url(cfg), idle_since, config.get()
        )
        previous = current_idle_reason
        current_idle_reason = reason
        idle_tunnel_gen = artwork.tunnel_generation
        state.set_idle_payload(payload)
        state.set_mode(f"fallback:{reason}", idle_since)
        state.set_status_line(str(cfg.get("status_display") or "name"))
        if previous != reason:
            log.info("discord: custom presence active (%s)", reason)
        else:
            log.debug("discord: custom presence refreshed (%s)", reason)
        if bridge.ipc_open:
            bridge.update(payload, throttle=throttle, force=force)

    def send_update(meta: dict, wait_progress: bool, throttle: float | None = None, force: bool = False) -> None:
        nonlocal last_identity, last_seen_position, timer_pending, pending_prior, current_meta, current_image, last_payload, last_tunnel_gen, idle_since, current_idle_reason
        last_seen_position = None
        identity = identity_of(meta)
        changed = identity != last_identity
        last_identity = identity
        if wait_progress:
            prior = progress.seek_base(SEEK_BASE_MAX_AGE) or progress.snapshot(raw=True)
            changed_at = time.monotonic() if changed else None
            progress_snap = wait_for_progress(progress, changed_at, prior)
            timer_pending = progress_snap is None
            pending_prior = prior if timer_pending else None
        else:
            progress_snap = progress.snapshot()
            timer_pending = progress_snap is None
            pending_prior = None
        # the payload's art (or its absence) reflects this endpoint generation
        last_tunnel_gen = artwork.tunnel_generation
        if changed:
            artwork.begin_track()
        # art never blocks the publish: serve a cached link, otherwise take a
        # single non-blocking local read (so an already-updated -ca file ships
        # on the first send without flashing image-less); misses still go to
        # the art thread and arrive as an ("art", key, url) job
        image_url = artwork.cached_url(meta)
        if image_url is None:
            image_url = artwork.try_local_url(meta)
        if image_url is None:
            art_worker.request(meta)
        state.set_now_playing(meta, image_url)
        current_meta = meta
        current_image = image_url
        if mpris is not None:
            mpris.publish(meta, image_url, paused=False)
        mapping = config.get()
        payload = build_payload(
            meta,
            image_nonce.url_for(image_url),
            progress_snap,
            mapping,
        )
        line = status_line_for(mapping)
        if mapping.get("status_rotation"):
            payload["status_display_type"] = STATUS_DISPLAY_MAP[line]
        state.set_status_line(line)
        log.info(
            "now playing: %s | %s | %s%s",
            meta.get("title"),
            meta.get("artist", "?"),
            meta.get("album", "?"),
            f" | {progress_snap[0]:.0f}s of {progress_snap[1]:.0f}s" if progress_snap else "",
        )
        if bridge.activated:
            bridge.update(payload, throttle=throttle, force=force)
            idle_since = None
            current_idle_reason = None
            state.set_mode("music")
            state.set_idle_payload(None)
        else:
            log.debug("discord: presence gated (waiting for tunnel/approval), payload staged")
            publish_idle("pre-tunnel")
        last_payload = payload
        state.set_payload(payload)

    def clear_presence(paused: bool) -> None:
        nonlocal last_identity, current_meta, current_image
        state.set_payload(None)
        if paused:
            state.set_paused()
            if mpris is not None:
                mpris.publish(current_meta, current_image, paused=True)
        else:
            state.set_idle()
            current_meta = None
            current_image = None
            if mpris is not None:
                mpris.publish(None, None, paused=False)
        last_identity = None
        publish_idle("paused" if paused else "idle")

    def apply_art(key: tuple[str, str], url: str | None) -> None:
        """Attach an asynchronously resolved art URL to the current track.

        Runs on the worker thread as a job: all presence/MPRIS state stays
        single-threaded; the art thread only did the network waiting."""
        nonlocal current_image, last_payload
        if not active or current_meta is None:
            return
        if (current_meta.get("title") or "", current_meta.get("artist") or "") != key:
            return  # stale result for a track that is no longer current
        if not url or url == current_image:
            return
        current_image = url
        state.set_now_playing(current_meta, url)
        if mpris is not None:
            mpris.publish(current_meta, url, paused=False)
        if last_payload is None:
            return
        payload = dict(last_payload)
        payload["large_image"] = image_nonce.url_for(url)
        # the image-less publish dropped the hover text (assets without
        # large_image render a "?" tile): restore it alongside the image
        value = slot_value(config.get().get("large_text"), current_meta)
        if value:
            payload["large_text"] = value
        log.info("cover art attached: %s", url)
        if bridge.activated:
            bridge.update(payload, throttle=RESUME_THROTTLE, force=True)
        last_payload = payload
        state.set_payload(payload)

    last_identity: tuple[str, str, str] | None = None
    last_seen_position: float | None = None
    last_seen_seek = 0
    timer_pending = False
    pending_prior: tuple[float, float] | None = None
    current_meta: dict | None = None
    current_image: str | None = None
    active = False
    last_payload: dict | None = None
    last_job_at = 0.0
    rot_idx = 0
    last_rotation = time.monotonic()
    last_tunnel_gen = artwork.tunnel_generation
    idle_since: float | None = None
    current_idle_reason: str | None = None
    idle_tunnel_gen = artwork.tunnel_generation

    def status_line_for(mapping: dict) -> str:
        order = mapping.get("status_rotation_order") or []
        if mapping.get("status_rotation") and order:
            return order[rot_idx % len(order)]
        return mapping.get("status_display") or "state"

    def handle_job(job: "str | tuple") -> None:
        nonlocal last_job_at, last_seen_seek, active
        if isinstance(job, tuple):
            _, key, url = job
            apply_art(key, url)
            return
        if job == "activate":
            # the presence gate just opened: only publish when audio is live,
            # otherwise a paused/idle track would flash into Discord for the
            # fraction of a second before the pause watchdog clears it
            if progress.snapshot(max_age=PAUSE_TIMEOUT, raw=True) is None:
                log.debug("discord: gate opened while idle/paused, not publishing")
                if current_idle_reason is not None:
                    # refresh the same fallback (a local idle image can now
                    # be served through the freshly ready tunnel)
                    publish_idle(current_idle_reason, force=True)
                return
            job = "refresh"
        if job == "idle-refresh":
            # saved from the TUI/web UI (or the file changed): only repaint
            # Discord when the fallback is the activity actually on screen
            if current_idle_reason is not None:
                publish_idle(current_idle_reason, force=True)
            elif not active:
                publish_idle("idle", force=True)
            else:
                log.debug("custom presence saved; music presence stays live")
            return
        if job == "buttons-refresh":
            # custom buttons saved: repaint whichever activity Discord is
            # showing right now (music, pre-tunnel custom, paused or idle)
            if active and current_meta is not None:
                send_update(
                    current_meta, wait_progress=False,
                    throttle=RESUME_THROTTLE, force=True,
                )
            elif current_idle_reason is not None:
                publish_idle(current_idle_reason, force=True)
            else:
                log.debug("custom buttons saved; nothing is showing on Discord")
            return
        if job == "clear":
            log.info("metadata file gone or empty, clearing presence")
            clear_presence(paused=False)
            active = False
            return
        if job in ("update", "refresh"):
            last_job_at = time.monotonic()
            if not meta_path.exists():
                return
            meta = parse_metadata(meta_path)
            if meta is None:
                return
            if not meta.get("title"):
                log.info("no track in metadata, clearing presence")
                clear_presence(paused=False)
                active = False
                return
            send_update(
                meta,
                wait_progress=(job == "update"),
                throttle=(RESUME_THROTTLE if job == "refresh" else None),
            )
            last_seen_seek = progress.seek_seq
            active = True

    # startup: fill Discord with the custom presence right away when enabled
    # (otherwise the presence gate stays closed until the tunnel is ready)
    if idle_config.get().get("enabled"):
        publish_idle("idle")

    while not stop_event.is_set():
        try:
            first = jobs.get(timeout=0.5)
        except queue.Empty:
            first = None
        if first is not None:
            batch: "list[str | tuple]" = [first]
            try:
                while True:
                    nxt = jobs.get_nowait()
                    # consecutive plain jobs collapse into the newest (burst
                    # coalescing), but an art result never swallows a pending
                    # update/clear — dropping that would skip a publish.
                    # buttons-refresh is never merged either way: it must not
                    # swallow a queued clear/activate, and a following update
                    # must still re-read the metadata file.
                    if (
                        isinstance(nxt, str)
                        and isinstance(batch[-1], str)
                        and nxt != "buttons-refresh"
                        and batch[-1] != "buttons-refresh"
                    ):
                        batch[-1] = nxt
                    else:
                        batch.append(nxt)
            except queue.Empty:
                pass
            for job in batch:
                handle_job(job)
            continue
        if idle_config.reload_if_changed():
            if current_idle_reason is not None:
                publish_idle(current_idle_reason, force=True)
            elif not active:
                publish_idle("idle", force=True)
        if active and progress.stale(PAUSE_TIMEOUT):
            log.info("playback paused or stream ended, clearing presence")
            clear_presence(paused=True)
            active = False
        elif not active:
            snap = progress.snapshot(max_age=PAUSE_TIMEOUT, raw=True)
            if snap is not None:
                if last_seen_position is not None and abs(snap[0] - last_seen_position) >= 0.5:
                    if meta_path.exists():
                        meta = parse_metadata(meta_path)
                        if meta and meta.get("title"):
                            log.info("playback resumed, restoring presence")
                            send_update(meta, wait_progress=False, throttle=RESUME_THROTTLE)
                            active = True
                else:
                    last_seen_position = snap[0]
        elif progress.seek_seq != last_seen_seek and debouncer.last_schedule <= last_job_at:
            last_seen_seek = progress.seek_seq
            if current_meta is not None and meta_path.exists():
                log.info("track seek detected, updating presence timer")
                send_update(current_meta, wait_progress=False, throttle=RESUME_THROTTLE, force=True)
        elif (
            active
            and current_meta is not None
            and artwork.tunnel_generation != last_tunnel_gen
        ):
            # tunnel endpoint changed (ready / lost / restarted): refresh the
            # art now instead of waiting for the next heartbeat, so a track
            # that started during tunnel warmup gets its cover the moment the
            # endpoint comes up. A warm cache hit rides the usual art job; a
            # miss goes to the art thread, which sees the new endpoint.
            last_tunnel_gen = artwork.tunnel_generation
            log.debug("tunnel endpoint changed (gen %s), refreshing cover art", last_tunnel_gen)
            image_url = artwork.cached_url(current_meta)
            if image_url is None:
                art_worker.request(current_meta)
            else:
                jobs.put((
                    "art",
                    (current_meta.get("title") or "", current_meta.get("artist") or ""),
                    image_url,
                ))
        elif (
            current_idle_reason is not None
            and artwork.tunnel_generation != idle_tunnel_gen
        ):
            # a local idle image is served through the tunnel too: refresh the
            # custom presence the moment the endpoint changes (ready/lost)
            idle_tunnel_gen = artwork.tunnel_generation
            log.debug(
                "tunnel endpoint changed (gen %s), refreshing custom presence",
                idle_tunnel_gen,
            )
            publish_idle(current_idle_reason)
        elif (
            last_payload is not None
            and bridge.activated
            and bridge.idle_for() >= bridge.min_interval
            and time.monotonic() - debouncer.last_schedule >= HEARTBEAT_QUIET
        ):
            payload = dict(last_payload)
            mapping = config.get()
            if current_meta is not None:
                # non-blocking cache lookup: a missing/expired link no longer
                # uploads inline (that could stall the worker for the whole
                # upload+verify chain) — the art thread re-resolves instead
                image_url = artwork.cached_url(current_meta)
                if image_url != current_image:
                    current_image = image_url
                    if mpris is not None:
                        mpris.publish(current_meta, image_url, paused=False)
                if image_url:
                    payload["large_image"] = image_nonce.url_for(image_url)
                    value = slot_value(mapping.get("large_text"), current_meta)
                    if value:
                        payload["large_text"] = value
                    else:
                        payload.pop("large_text", None)
                else:
                    # no public art url: send no assets at all, an assets
                    # block without large_image renders a "?" tile
                    payload.pop("large_image", None)
                    payload.pop("large_text", None)
                    art_worker.request(current_meta)
            if mapping.get("status_rotation"):
                order = mapping.get("status_rotation_order") or []
                nowm = time.monotonic()
                if len(order) > 1 and nowm - last_rotation >= mapping.get(
                    "status_rotation_interval", 30
                ):
                    rot_idx = (rot_idx + 1) % len(order)
                    last_rotation = nowm
                    log.info("member-list line rotated to %s", order[rot_idx])
                line = status_line_for(mapping)
                payload["status_display_type"] = STATUS_DISPLAY_MAP[line]
                state.set_status_line(line)
            bridge.update(payload, force=True)
        elif timer_pending:
            snap = progress.snapshot(max_age=PAUSE_TIMEOUT, raw=True)
            if (
                snap is not None
                and snap != pending_prior
                and new_track_signature(snap, pending_prior)
                and meta_path.exists()
            ):
                meta = parse_metadata(meta_path)
                if meta and meta.get("title"):
                    log.info("track progress arrived, refreshing presence timer")
                    send_update(meta, wait_progress=False, throttle=RESUME_THROTTLE)
        # custom-presence keep-alive: a separate check, because the idle/paused
        # branch above owns the tick whenever no track is active
        if (
            current_idle_reason is not None
            and bridge.ipc_open
            and bridge.idle_for() >= bridge.min_interval
            and time.monotonic() - debouncer.last_schedule >= HEARTBEAT_QUIET
        ):
            publish_idle(current_idle_reason, force=True, throttle=None)
    bridge.close()
