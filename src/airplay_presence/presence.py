from __future__ import annotations

import logging
import queue
import threading
import time
from urllib.parse import quote_plus

from pypresence import ActivityType, Presence
from pypresence.exceptions import (
    InvalidID, PipeClosed, PyPresenceException, ResponseTimeout, ServerError,
)

from .constants import (
    ACTIVITY_TYPE_MAP, APPLE_MUSIC, APPLE_MUSIC_TEXT, BUTTON_LABEL_LIMIT,
    BUTTON_MAX_COUNT, BUTTON_TOKEN_KEYS, BUTTON_TOKEN_RE, CUSTOM_PREFIX,
    IDENTITY_KEYS, RESUME_THROTTLE, SLOTS, STATUS_DISPLAY_MAP,
)
from .utils import clean_value, clip, valid_button_url


log = logging.getLogger("airplay-presence")

class PresenceBridge:
    def __init__(
        self,
        client_id: str,
        min_interval: float,
        dry_run: bool,
        require_activation: bool = False,
    ):
        self.client_id = client_id
        self.min_interval = min_interval
        self.dry_run = dry_run
        self._rpc: Presence | None = None
        self._last_send = 0.0
        self._last_identity: dict | None = None
        self._cleared = True
        self._queue: "queue.Queue[tuple[str, dict | None, float | None, bool] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._failed = threading.Event()
        self._stop_event = threading.Event()
        # presence gate: when required, nothing is sent to Discord until
        # activate() is called (tunnel ready, or the user approved starting
        # without the tunnel). No IPC connection is even attempted before —
        # unless the custom presence is enabled, in which case allow_ipc()
        # opens the connection early and the fallback activity is published
        # while music stays staged.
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
        """True once the Discord IPC connection is allowed (music or custom)."""
        return self._ipc_open.is_set()

    def allow_ipc(self, reason: str = "") -> bool:
        """Open the IPC gate without approving music presence.

        Used by the custom fallback presence: Discord connects and shows the
        configured activity while real tracks keep waiting for activate().
        Returns True only the first time.
        """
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
        """One-word state for the UI: waiting/connecting/connected/..."""
        if self.dry_run:
            return "dry-run"
        if not self._ipc_open.is_set():
            return "waiting for tunnel"
        if self._status == "waiting for tunnel":
            return "connecting"
        return self._status

    def activate(self, reason: str = "") -> bool:
        """Open the music gate. Idempotent; returns True only the first time."""
        newly = False
        if self.gate_required and not self._activation.is_set():
            self._activation_reason = reason or "approved"
            log.info("discord presence gate opened: %s", self._activation_reason)
            self._activation.set()
            newly = True
        self._ipc_open.set()
        return newly

    @property
    def last_send_age(self) -> "float | None":
        if self._last_send <= 0.0:
            return None
        return time.monotonic() - self._last_send

    def update(self, payload: dict, throttle: float | None = None, force: bool = False) -> None:
        if not self._ipc_open.is_set():
            return  # gated: never queue work for a Discord IPC we have not opened
        self._queue.put(("update", payload, throttle, force))

    def clear(self) -> None:
        if not self._ipc_open.is_set():
            return
        self._queue.put(("clear", None, RESUME_THROTTLE, False))

    def close(self) -> None:
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=5)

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
            self._process(*item)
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
                rpc = Presence(self.client_id)
                rpc.connect()
            except InvalidID:
                self._status = "rejected client ID"
                log.error(
                    "Discord rejected client ID %r; create an application at "
                    "https://discord.com/developers/applications and use its Application ID",
                    self.client_id,
                )
                return False
            except (PyPresenceException, OSError) as exc:
                log.warning("Discord not reachable (%s), retrying in %.0fs", exc, backoff)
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
        for op, payload, hint, force in self._absorb(op, payload, hint, force):
            self._dispatch(op, payload, force)

    def _absorb(self, op: str, payload: dict | None, hint: float | None, force: bool) -> "list[tuple[str, dict | None, float | None, bool]]":
        items: "list[tuple[str, dict | None, float | None, bool]]" = [(op, payload, hint, force)]
        while True:
            try:
                nxt = self._queue.get_nowait()
            except queue.Empty:
                break
            if nxt is None:
                self._queue.put(nxt)
                break
            items.append(nxt)
        out: "list[tuple[str, dict | None, float | None, bool]]" = []
        for it in items:
            if out and out[-1][0] == "update" and it[0] in ("update", "clear"):
                out[-1] = it
            else:
                out.append(it)
        if len(out) < len(items):
            log.info("discord: coalesced %d queued updates", len(items) - len(out))
        return out

    def _dispatch(self, op: str, payload: dict | None, force: bool) -> None:
        if op == "update":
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
        return time.monotonic() - self._last_send

    def _throttle(self, min_wait: float) -> None:
        wait = self._last_send + min_wait - time.monotonic()
        if wait > 0.5:
            log.info("discord: rate limit, sending in %.0fs", wait)
        if wait > 0:
            time.sleep(wait)

    def _send(self, op: str, payload: dict | None) -> bool:
        for _ in range(4):
            if self.dry_run:
                log.info("dry-run %s: %s", op, payload)
                self._last_send = time.monotonic()
                return True
            try:
                if op == "update":
                    timer = ""
                    if payload.get("start"):
                        timer = f", start={payload['start']} end={payload.get('end', '?')}"
                    log.debug(
                        "discord: sending %s: name=%r details=%r state=%r large_text=%r "
                        "large_image=%s status_display=%s buttons=%r (activity=%r%s)",
                        op,
                        payload.get("name"), payload.get("details"), payload.get("state"),
                        payload.get("large_text"), payload.get("large_image"),
                        payload.get("status_display_type"), payload.get("buttons"),
                        payload.get("activity_type"),
                        timer,
                    )
                    self._rpc.update(**payload)
                else:
                    self._rpc.clear()
                self._last_send = time.monotonic()
                return True
            except ServerError as exc:
                if "rate" in str(exc).lower():
                    log.warning("rate limited by Discord, waiting %.0fs", self.min_interval)
                    time.sleep(self.min_interval)
                    continue
                log.error("Discord rejected %s: %s", op, exc)
                return False
            except (PipeClosed, ResponseTimeout, OSError) as exc:
                log.warning("Discord connection lost (%s), reconnecting", exc)
                self._reconnect()
                if self._rpc is None:
                    return False
                continue
            except PyPresenceException as exc:
                log.error("presence %s failed: %s", op, exc)
                return False
        log.error("giving up on presence %s after repeated failures", op)
        return False

    def _reconnect(self) -> None:
        self._disconnect()
        self._status = "reconnecting"
        self._last_identity = None
        self._cleared = True
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                rpc = Presence(self.client_id)
                rpc.connect()
            except (PyPresenceException, OSError) as exc:
                log.warning("reconnect failed (%s), retrying in %.0fs", exc, backoff)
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

def slot_value(field: str | None, meta: dict) -> str | None:
    """Resolve one presence slot from the config field mapping."""
    if not field or field == "none":
        return None
    if field == APPLE_MUSIC:
        value = clip(APPLE_MUSIC_TEXT)
    elif field.startswith(CUSTOM_PREFIX):
        value = clip(clean_value(field[len(CUSTOM_PREFIX):]))
    else:
        value = clip(meta.get(field))
    return value or None


# ------------------------------------------------------------ custom buttons

def _expand_tokens(template: str, meta: dict | None, url_encode: bool = False) -> str:
    """Substitute {title}/{artist}/... tokens; unknown braces stay literal."""
    if not template:
        return ""

    def replace(match) -> str:
        name = match.group(1).strip().lower().replace(" ", "_")
        key = BUTTON_TOKEN_KEYS.get(name)
        if key is None:
            return match.group(0)
        value = str((meta or {}).get(key) or "")
        return quote_plus(value) if url_encode else value

    return BUTTON_TOKEN_RE.sub(replace, template)


def _has_token(template: str) -> bool:
    return any(
        match.group(1).strip().lower().replace(" ", "_") in BUTTON_TOKEN_KEYS
        for match in BUTTON_TOKEN_RE.finditer(template or "")
    )


def resolve_button(
    slot: dict,
    meta: dict | None,
    for_idle: bool = False,
) -> "tuple[dict | None, str]":
    """Resolve one configured button to Discord's {label, url} form.

    Returns (button, reason): button is None whenever the slot is off, needs a
    track it does not have (custom presence), or fails Discord's limits, and
    reason is a short human-readable status used by the editors.
    """
    if not isinstance(slot, dict) or not slot.get("enabled"):
        return None, "off"
    label = str(slot.get("label") or "")
    url = str(slot.get("url") or "")
    if not label.strip():
        return None, "missing label"
    if not url.strip():
        return None, "missing URL"
    if for_idle and (_has_token(label) or _has_token(url)):
        # idle/paused has no track metadata to expand against
        return None, "needs a track"
    text = clean_value(_expand_tokens(label, meta))[:BUTTON_LABEL_LIMIT].strip()
    if not text:
        return None, "missing label"
    link = _expand_tokens(url, meta, url_encode=True).strip()
    if not valid_button_url(link):
        return None, "URL must be http(s)"
    return {"label": text, "url": link}, "ok"


def resolve_buttons(
    mapping: dict | None,
    meta: dict | None,
    for_idle: bool = False,
) -> list[dict]:
    """The buttons Discord should receive for this payload (possibly empty)."""
    if not mapping or not mapping.get("buttons_enabled"):
        return []
    if for_idle:
        if not mapping.get("buttons_on_idle"):
            return []
    elif not mapping.get("buttons_on_music"):
        return []
    out: list[dict] = []
    for slot in (mapping.get("buttons") or [])[:BUTTON_MAX_COUNT]:
        button, _reason = resolve_button(slot, meta, for_idle=for_idle)
        if button is not None:
            out.append(button)
    return out[:BUTTON_MAX_COUNT]


def build_payload(
    meta: dict,
    image_url: str | None,
    progress: tuple[float, float] | None,
    mapping: dict[str, str],
) -> dict:
    payload = {"activity_type": ActivityType.LISTENING}
    for slot in SLOTS:
        value = slot_value(mapping.get(slot), meta)
        if value:
            payload[slot] = value
    if image_url:
        payload["large_image"] = image_url
    else:
        # an assets block without large_image makes Discord render a grey
        # "?" tile — with no public art url, send no assets at all (the
        # hover text returns with the image once art resolves)
        payload.pop("large_text", None)
    display = mapping.get("status_display")
    if display not in payload:
        display = "name"
    payload["status_display_type"] = STATUS_DISPLAY_MAP[display]
    if progress and progress[1] > 0:
        position, duration = progress
        now = int(time.time())
        payload["start"] = now - int(position)
        if duration > position:
            payload["end"] = now + int(duration - position)
    buttons = resolve_buttons(mapping, meta)
    if buttons:
        payload["buttons"] = buttons
    return payload


def build_idle_payload(
    idle: dict,
    image: str | None,
    idle_since: float | None,
    mapping: dict | None = None,
) -> dict:
    """Build the custom presence shown while idle, paused, or pre-tunnel.

    `image` is already resolved to the value Discord should receive (a URL,
    a Discord asset key, or the tunnel's local /idle-art link) — None omits
    the whole assets block so Discord never renders a grey "?" tile.
    `mapping` is the presence config: its custom buttons are attached when
    the idle scope is enabled (track placeholders are skipped there).
    """
    payload = {
        "activity_type": ACTIVITY_TYPE_MAP.get(
            str(idle.get("activity_type") or ""), ACTIVITY_TYPE_MAP["listening"]
        )
    }
    for slot in ("name", "details", "state"):
        value = clip(clean_value(str(idle.get(slot) or "")))
        if value:
            payload[slot] = value
    if image:
        payload["large_image"] = image
        value = clip(clean_value(str(idle.get("large_text") or "")))
        if value:
            payload["large_text"] = value
    display = idle.get("status_display")
    if display not in payload:
        # NAME needs a name line; fall back to whichever line actually exists
        display = next((slot for slot in ("name", "details", "state") if slot in payload), "name")
    payload["status_display_type"] = STATUS_DISPLAY_MAP[display]
    if idle.get("show_timer") and idle_since is not None:
        payload["start"] = int(idle_since)
    buttons = resolve_buttons(mapping, None, for_idle=True)
    if buttons:
        payload["buttons"] = buttons
    return payload
