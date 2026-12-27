from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable

from pypresence import Presence
from pypresence.exceptions import (
    InvalidID,
    PipeClosed,
    PyPresenceException,
    ResponseTimeout,
    ServerError,
)

from ..constants import IDENTITY_KEYS, RESUME_THROTTLE
from ..core.clock import Clock, SystemClock

log = logging.getLogger("airplay-presence")

# (op, payload, throttle hint, force); None ends the sender thread
_Item = tuple[str, dict | None, float | None, bool]


def _describe(exc: Exception) -> str:
    # str(KeyError("evt")) is just "'evt'"
    return str(exc) if isinstance(exc, (PyPresenceException, OSError)) else repr(exc)


class PyPresenceTransport:
    """Production Discord IPC transport backed by ``pypresence.Presence``."""

    def __init__(self, client_id: str) -> None:
        self._rpc = Presence(client_id)

    def connect(self) -> None:
        self._rpc.connect()

    def update(self, **payload: Any) -> None:
        self._rpc.update(**payload)

    def clear(self) -> None:
        self._rpc.clear()

    def close(self) -> None:
        self._rpc.close()


class _SendQueue(queue.Queue):
    """FIFO that folds a new send into the one still waiting at its tail.

    Nothing drains the queue while Discord is closed, yet the heartbeat keeps
    adding to it. The rules are those of ``PresenceService._absorb``, except that
    a second clear in a row adds nothing. ``_put`` is ``queue.Queue``'s own
    extension point and runs under its lock, so a fold never races the sender
    thread's ``get``.
    """

    def _put(self, item: _Item | None) -> None:
        if item is not None:
            op, payload, hint, force = item
            if self._tail_op() == "update":
                waiting = self.queue.pop()
                if op == "update" and hint is None:
                    # a heartbeat must not slow down the seek it replaces
                    item = (op, payload, waiting[2], force)
            if op == "clear" and self._tail_op() == "clear":
                return
        super()._put(item)

    def _tail_op(self) -> str | None:
        """The waiting op at the tail; None when empty or closed (the sentinel stays put)."""
        tail = self.queue[-1] if self.queue else None
        return tail[0] if tail is not None else None


class PresenceService:
    """Discord Rich Presence sender with FIFO queue, coalescing, throttling, and 2-stage gate."""

    def __init__(
        self,
        client_id: str,
        min_interval: float,
        dry_run: bool,
        require_activation: bool = False,
        transport_factory: Callable[[str], Any] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.client_id = client_id
        self.min_interval = min_interval
        self.dry_run = dry_run
        self._transport_factory = transport_factory if transport_factory is not None else PyPresenceTransport
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._rpc: Any = None
        self._last_send = 0.0
        # No send before this: the heartbeat brings a failed payload back at every tick
        self._hold_until = 0.0
        self._last_identity: dict | None = None
        self._cleared = True
        self._queue: queue.Queue[_Item | None] = _SendQueue()
        self._thread: threading.Thread | None = None
        self._failed = threading.Event()
        self._stop_event = threading.Event()

        self.gate_required = require_activation
        self._activation = threading.Event()
        if not require_activation:
            self._activation.set()
        self._ipc_open = threading.Event()
        if not require_activation:
            self._ipc_open.set()
        self._activation_reason: str | None = None
        self._status = "waiting for tunnel" if require_activation else "idle"

    @property
    def ipc_open(self) -> bool:
        return self._ipc_open.is_set()

    def allow_ipc(self, reason: str = "") -> bool:
        if self._ipc_open.is_set():
            return False
        log.info("discord presence available: %s", reason or "custom presence enabled")
        self._ipc_open.set()
        return True

    def start(self, failed: threading.Event, stop_event: threading.Event) -> None:
        self._failed = failed
        self._stop_event = stop_event
        self._thread = threading.Thread(target=self._run, name="discord", daemon=True)
        self._thread.start()

    @property
    def connected(self) -> bool:
        return self.dry_run or self._rpc is not None

    @property
    def activated(self) -> bool:
        return self._activation.is_set()

    @property
    def activation_reason(self) -> str | None:
        return self._activation_reason

    @property
    def status(self) -> str:
        if self.dry_run:
            return "dry-run"
        if not self._ipc_open.is_set():
            return "waiting for tunnel"
        if self._status == "waiting for tunnel":
            return "connecting"
        return self._status

    def activate(self, reason: str = "") -> bool:
        newly = False
        if self.gate_required and not self._activation.is_set():
            self._activation_reason = reason or "approved"
            log.info("discord presence gate opened: %s", self._activation_reason)
            self._activation.set()
            newly = True
        self._ipc_open.set()
        return newly

    @property
    def last_send_age(self) -> float | None:
        if self._last_send <= 0.0:
            return None
        return self._clock.monotonic() - self._last_send

    def update(self, payload: dict, throttle: float | None = None, force: bool = False) -> None:
        if not self._ipc_open.is_set():
            return
        self._queue.put(("update", payload, throttle, force))

    def clear(self) -> None:
        if not self._ipc_open.is_set():
            return
        self._queue.put(("clear", None, RESUME_THROTTLE, False))

    def close(self) -> None:
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        if not self._ipc_open.is_set():
            log.info(
                "Discord presence on hold until the cover-art tunnel is ready "
                "(enable the custom presence or approve starting without it)"
            )
            while not self._ipc_open.is_set():
                if self._stop_event.wait(0.25):
                    return
        if not self._connect():
            self._failed.set()
            self._stop_event.set()
            return
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self._process(*item)
            except Exception:
                log.exception("unexpected error in the Discord sender, carrying on")
        self._disconnect()

    def _connect(self) -> bool:
        if self.dry_run:
            self._status = "dry-run"
            log.info("dry run: skipping Discord connection")
            return True
        self._status = "connecting"
        backoff = 5.0
        while not self._stop_event.is_set():
            try:
                rpc = self._transport_factory(self.client_id)
                rpc.connect()
            except InvalidID:
                self._status = "rejected client ID"
                log.error(
                    "Discord rejected client ID %r; create an application at "
                    "https://discord.com/developers/applications and use its Application ID",
                    self.client_id,
                )
                return False
            except Exception as exc:
                log.warning(
                    "Discord not reachable (%s), retrying in %.0fs", _describe(exc), backoff
                )
                if self._stop_event.wait(backoff):
                    return False
                backoff = min(backoff * 2, 60)
                continue
            self._rpc = rpc
            self._last_send = 0.0
            self._status = "connected"
            log.info("connected to Discord IPC")
            return True
        return False

    def _process(self, op: str, payload: dict | None, hint: float | None, force: bool) -> None:
        if op == "update":
            assert payload is not None
            identity = {key: payload.get(key) for key in IDENTITY_KEYS}
            identity["has_timer"] = bool(payload.get("start"))
            if not force and not self._cleared and identity == self._last_identity:
                log.info("discord: skipped (payload unchanged)")
                return
            throttle = hint or (RESUME_THROTTLE if self._cleared else self.min_interval)
            self._throttle(throttle)
        else:
            if self._cleared:
                return
            self._throttle(RESUME_THROTTLE)
        for item_op, item_payload, _item_hint, item_force in self._absorb(op, payload, hint, force):
            self._dispatch(item_op, item_payload, item_force)

    def _absorb(
        self, op: str, payload: dict | None, hint: float | None, force: bool
    ) -> list[tuple[str, dict | None, float | None, bool]]:
        items: list[tuple[str, dict | None, float | None, bool]] = [(op, payload, hint, force)]
        while True:
            try:
                nxt = self._queue.get_nowait()
            except queue.Empty:
                break
            if nxt is None:
                self._queue.put(nxt)
                break
            items.append(nxt)
        out: list[tuple[str, dict | None, float | None, bool]] = []
        for it in items:
            # Consecutive updates fold into newest; update+clear folds into clear;
            # clear+update MUST stay intact so _cleared flips properly.
            if out and out[-1][0] == "update" and it[0] in ("update", "clear"):
                out[-1] = it
            else:
                out.append(it)
        if len(out) < len(items):
            log.info("discord: coalesced %d queued updates", len(items) - len(out))
        return out

    def _dispatch(self, op: str, payload: dict | None, force: bool) -> None:
        if op == "update":
            assert payload is not None
            identity = {key: payload.get(key) for key in IDENTITY_KEYS}
            identity["has_timer"] = bool(payload.get("start"))
            if not force and not self._cleared and identity == self._last_identity:
                log.info("discord: skipped (payload unchanged)")
                return
            if self._send("update", payload):
                self._last_identity = identity
                self._cleared = False
                log.info("discord: presence updated")
        else:
            if self._cleared:
                return
            if self._send("clear", None):
                self._last_identity = None
                self._cleared = True
                log.info("discord: presence cleared")

    def idle_for(self) -> float:
        return self._clock.monotonic() - self._last_send

    def _throttle(self, min_wait: float) -> None:
        wait = max(self._last_send + min_wait, self._hold_until) - self._clock.monotonic()
        if wait > 0.5:
            log.info("discord: rate limit, sending in %.0fs", wait)
        if wait > 0:
            self._clock.sleep(wait)

    def _hold(self) -> None:
        self._hold_until = self._clock.monotonic() + max(self.min_interval, RESUME_THROTTLE)

    def _send(self, op: str, payload: dict | None) -> bool:
        reopened = False
        for _ in range(4):
            if self.dry_run:
                log.info("dry-run %s: %s", op, payload)
                self._last_send = self._clock.monotonic()
                return True
            if self._rpc is None:
                # The connection went down with an earlier payload, or just now with this one
                self._reconnect()
                if self._rpc is None:
                    return False
                reopened = True
            try:
                if op == "update":
                    assert payload is not None
                    timer = ""
                    if payload.get("start"):
                        timer = f", start={payload['start']} end={payload.get('end', '?')}"
                    log.debug(
                        "discord: sending %s: name=%r details=%r state=%r large_text=%r "
                        "large_image=%s status_display=%s buttons=%r (activity=%r%s)",
                        op,
                        payload.get("name"),
                        payload.get("details"),
                        payload.get("state"),
                        payload.get("large_text"),
                        payload.get("large_image"),
                        payload.get("status_display_type"),
                        payload.get("buttons"),
                        payload.get("activity_type"),
                        timer,
                    )
                    self._rpc.update(**payload)
                else:
                    self._rpc.clear()
                self._last_send = self._clock.monotonic()
                return True
            except ServerError as exc:
                if "rate" in str(exc).lower():
                    log.warning("rate limited by Discord, waiting %.0fs", self.min_interval)
                    self._clock.sleep(self.min_interval)
                    continue
                log.error("Discord rejected %s: %s", op, exc)
                self._hold()
                return False
            except (PipeClosed, ResponseTimeout, OSError) as exc:
                log.warning("Discord connection lost (%s), reconnecting", exc)
                self._reconnect()
                if self._rpc is None:
                    return False
                continue
            except PyPresenceException as exc:
                log.error("presence %s failed: %s", op, exc)
                self._hold()
                return False
            except Exception as exc:
                # pypresence has no exception of its own for a close frame (KeyError)
                # or a truncated reply (JSONDecodeError): the connection is gone
                self._disconnect()
                if reopened:
                    log.error("giving up on presence %s: %s", op, _describe(exc))
                    self._hold()
                    return False
                log.warning("Discord connection lost (%s), reconnecting", _describe(exc))
        log.error("giving up on presence %s after repeated failures", op)
        self._hold()
        return False

    def _reconnect(self) -> None:
        self._disconnect()
        self._status = "reconnecting"
        self._last_identity = None
        self._cleared = True
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                rpc = self._transport_factory(self.client_id)
                rpc.connect()
            except Exception as exc:
                log.warning("reconnect failed (%s), retrying in %.0fs", _describe(exc), backoff)
                if self._stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, 60)
                continue
            self._rpc = rpc
            self._status = "connected"
            log.info("reconnected to Discord IPC")
            return

    def _disconnect(self) -> None:
        if self._rpc is not None:
            try:
                self._rpc.close()
            except Exception:
                pass
            self._rpc = None
        self._status = "disconnected"
