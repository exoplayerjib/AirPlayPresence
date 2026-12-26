"""Textual terminal UI for airplay-presence.

Layout (top to bottom): a status header with live service pills, an optional
tunnel/presence banner, a centered now-playing hero with the main progress
bar, two detail cards (Discord payload, session & services), a toggleable
interactive log pane (split or fullscreen), and a clickable action bar.

The app never touches other threads' state directly: every value is read
through plain snapshots (AppState.snapshot/payload, PresenceBridge.status,
CloudflareTunnel.snapshot, ArtworkResolver.cache_entries, WebUIManager.state).
All work runs in a single interval tick on the Textual thread.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from rich.table import Table
from rich.text import Text

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Input, Label, RichLog, Select, Static

from ..constants import (
    APPLE_MUSIC,
    ART_TTL,
    BUTTON_LABEL_LIMIT,
    BUTTON_MAX_COUNT,
    BUTTON_URL_LIMIT,
    CUSTOM_PREFIX,
    DEFAULT_BUTTON,
    DEFAULT_CONFIG,
    FIELD_LIMIT,
    LOG_LEVEL_OPTIONS,
    ROTATION_MAX_INTERVAL,
    ROTATION_MIN_INTERVAL,
    SLOTS,
    STATUS_DISPLAY_OPTIONS,
    TUI_COMPACT_WIDTH,
    TUI_TICK,
)
from ..artwork import idle_image_target, local_idle_image_ok
from ..config import normalize_buttons_config, valid_source
from ..presence import resolve_button, slot_value

log = logging.getLogger("airplay-presence")

# palette (dark, Discord-adjacent)
ACCENT = "#5865f2"
ACCENT_SOFT = "#8b93ff"
OK = "#23a55a"
WARN = "#f0b232"
ERR = "#f23f43"
DIM = "#8b93a7"
FAINT = "#5b6273"
TEXT = "#e8eaf0"
CARD_BG = "#14171f"
SURFACE = "#0f1117"
LINE = "#262b36"

TONE_COLORS = {
    "ok": OK,
    "warn": WARN,
    "error": ERR,
    "err": ERR,
    "accent": ACCENT,
    "dim": DIM,
    "faint": FAINT,
}

# below this terminal width a 50/50 split leaves the main pane unusable,
# so the log pane takes the whole width instead
SPLIT_MIN_WIDTH = 110

# tunnel states that will not recover on their own without intervention
TUNNEL_ERROR_STATES = (
    "cloudflared not found",
    "cloudflared exited",
    "spawn failed",
    "no url",
    "art server failed",
)

# terminals silently drop very large OSC 52 payloads; above this size only a
# native clipboard helper is used
OSC52_MAX_CHARS = 100_000

LEVEL_ORDER = {"all": 0, "debug": logging.DEBUG, "info": logging.INFO,
               "warning": logging.WARNING, "error": logging.ERROR}

LEVEL_LABELS = {
    "all": "All levels",
    "debug": "Debug+",
    "info": "Info+",
    "warning": "Warn+",
    "error": "Errors",
}

PRESENCE_FIELD_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Title", "title"),
    ("Artist", "artist"),
    ("Album", "album"),
    ("Album artist", "album artist"),
    ("Genre", "genre"),
    ("Apple Music (fixed)", APPLE_MUSIC),
    ("Custom text…", "custom"),
    ("(nothing)", "none"),
)
PRESENCE_SLOT_LABELS: tuple[tuple[str, str], ...] = (
    ("name", "First line (Listening to …)"),
    ("details", "Second line"),
    ("state", "Third line"),
    ("large_text", "Fourth line (image text)"),
)
STATUS_DISPLAY_CHOICES: tuple[tuple[str, str], ...] = (
    ("First line (Apple Music)", "name"),
    ("Second line", "details"),
    ("Third line", "state"),
)
STATUS_DISPLAY_LABELS: dict[str, str] = {
    value: label for label, value in STATUS_DISPLAY_CHOICES
}
ROTATION_INTERVAL_CHOICES: tuple[tuple[str, int], ...] = (
    ("15 s", 15),
    ("30 s", 30),
    ("1 min", 60),
    ("2 min", 120),
    ("5 min", 300),
)


def _rotation_interval_options(current: int) -> list[tuple[str, int]]:
    options = list(ROTATION_INTERVAL_CHOICES)
    if all(value != current for _label, value in options):
        options.append((f"{current} s", current))
        options.sort(key=lambda item: item[1])
    return options


def _split_slot_source(value: str | None) -> tuple[str, str]:
    text = str(value or "title")
    if text.startswith(CUSTOM_PREFIX):
        return "custom", text[len(CUSTOM_PREFIX):]
    if valid_source(text):
        return text, ""
    return "title", ""


def fmt_time(seconds: float | None) -> str:
    if seconds is None:
        return "-:--"
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def fmt_ago(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    seconds = max(0.0, float(seconds))
    if seconds < 1:
        return "now"
    if seconds < 60:
        return f"{seconds:.0f}s ago"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m ago"
    return f"{seconds / 3600:.1f}h ago"


def _short_url(url: str, limit: int = 64) -> str:
    if len(url) <= limit:
        return url
    return url[: limit - 1] + "…"


_COVER_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def cover_info(path: Path) -> dict:
    """Stat (and, when the stamp moved, re-validate) the local cover file.

    Cached by (size, mtime_ns): the TUI asks once per tick, and re-reading a
    150 KB JPEG four times a second just to re-validate it is pure waste.
    """
    from ..artwork import valid_art_bytes

    key = str(path)
    try:
        stat = path.stat()
    except OSError:
        _COVER_CACHE.pop(key, None)
        return {"exists": False, "size": 0, "valid": False, "empty": True, "age": 0.0}
    stamp = (stat.st_size, stat.st_mtime_ns)
    cached = _COVER_CACHE.get(key)
    if cached is None or cached[0] != stamp:
        try:
            data = path.read_bytes()
        except OSError:
            data = b""
        info = {
            "exists": True,
            "size": len(data),
            "valid": bool(data) and valid_art_bytes(data),
            "empty": not data,
            "age": 0.0,
        }
        _COVER_CACHE[key] = (stamp, info)
        cached = (stamp, info)
    info = dict(cached[1])
    info["age"] = max(0.0, time.time() - stat.st_mtime)
    return info


def describe_cover(path: Path) -> str:
    info = cover_info(path)
    if not info["exists"]:
        return "missing"
    if info["empty"]:
        return f"empty ({path.name})"
    kind = "valid JPEG" if info["valid"] else "placeholder / wrong format"
    return f"{info['size']} bytes, {kind}, changed {fmt_ago(info['age'])}"


def copy_to_system_clipboard(text: str) -> bool:
    """Best-effort native clipboard (OSC 52 is the terminal-side fallback)."""
    for command in (
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
        ["pbcopy"],
    ):
        if shutil.which(command[0]) is None:
            continue
        try:
            done = subprocess.run(
                command,
                input=text.encode("utf-8", "replace"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False


@dataclass
class UiContext:
    """Everything the UI may read or ask for, wired up by __main__."""

    state: object
    ring: object
    bridge: object
    tunnel: object
    artwork: object
    config_path: Path
    cover_path: Path
    config: object | None = None
    idle_config: object | None = None
    on_config_change: "Callable[[], None] | None" = None
    on_idle_change: "Callable[[], None] | None" = None
    on_buttons_change: "Callable[[], None] | None" = None
    webui: object | None = None
    mpris: object | None = None
    uxplay: tuple | None = None
    local_art: object | None = None
    stop_event: threading.Event | None = None
    activate_discord: "Callable[[str], bool] | None" = None
    on_tick: "Callable[[], None] | None" = None
    on_quit: "Callable[[], None] | None" = None
    detachable: bool = False
    dry_run: bool = False
    verbose: bool = False


class Pill(Static):
    """Small colored `name · state` chip used by the header."""

    def __init__(self, name: str, **kwargs) -> None:
        super().__init__("", **kwargs)
        self.pill_name = name
        self._sig: tuple[str, str] | None = None

    def set(self, text: str, tone: str = "dim") -> None:
        if (text, tone) == self._sig:
            return
        self._sig = (text, tone)
        color = TONE_COLORS.get(tone, DIM)
        label = Text()
        label.append(f" {self.pill_name}", style=f"bold {color}")
        if text:
            label.append(f" · {text}", style=TEXT if tone != "dim" else DIM)
        label.append(" ")
        self.update(label)


class ProgressBlock(Static):
    """The main, centered playback progress bar."""

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._position: float | None = None
        self._duration: float | None = None
        self._paused = False
        self._idle = True

    def set_progress(
        self,
        position: float | None,
        duration: float | None,
        paused: bool = False,
        idle: bool = False,
    ) -> None:
        current = (position, duration, paused, idle)
        if current == (self._position, self._duration, self._paused, self._idle):
            return
        self._position, self._duration, self._paused, self._idle = current
        self.refresh()

    def render(self) -> Text:
        width = max(12, self.size.width)
        if self._idle or not self._duration:
            bar = Text(no_wrap=True, overflow="crop")
            bar.append("╌" * width, style=FAINT)
            return bar
        duration = self._duration
        fraction = max(0.0, min(1.0, (self._position or 0.0) / duration))
        filled = int(round(fraction * width))
        filled = max(0, min(width, filled))
        color = WARN if self._paused else ACCENT
        bar = Text(no_wrap=True, overflow="crop")
        if filled:
            bar.append("█" * filled, style=f"bold {color}")
        if filled < width:
            rest = width - filled
            if not self._paused and filled:
                # a lighter "playhead" cell so the edge is easy to spot
                bar.append("█", style=f"bold {ACCENT_SOFT}")
                rest -= 1
            if rest > 0:
                bar.append("░" * rest, style="#262b36")
        return bar


class KeyValuePanel(Static):
    """Auto-height label/value block (rich table, wraps long values)."""

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._rows: list[tuple[str, str, str | None]] = []
        self._sig: tuple | None = None

    def set_rows(self, rows: list[tuple[str, str, str | None]]) -> None:
        signature = tuple((label, str(value), style) for label, value, style in rows)
        if signature == self._sig:
            return
        self._sig = signature
        self._rows = rows
        self.refresh()

    def render(self) -> Table:
        table = Table.grid(padding=(0, 2), expand=True)
        table.add_column(no_wrap=True, style=DIM)
        table.add_column(overflow="fold", ratio=1)
        for label, value, style in self._rows:
            table.add_row(label, Text(value, style=style) if style else Text(value))
        if not self._rows:
            table.add_row("", Text("-", style=FAINT))
        return table


class LogView(RichLog):
    """RichLog with working text selection.

    RichLog inherits `Widget.get_selection`, which extracts text from
    `self._render()` — for RichLog that is a RichVisual, not a Text/Content,
    so the base implementation always returns None and drag-selection copies
    nothing. The rendered strips hold the actual lines, so extract from those.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # width the current strips were rendered at; 0 until the pane is shown
        self.render_width = 0

    def on_resize(self, event) -> None:  # noqa: ANN001 - textual event
        super().on_resize(event)
        # RichLog renders each written line at the width it has *at write
        # time* and never re-renders. Opening the pane (or resizing the
        # terminal) therefore has to rebuild the existing strips, or they stay
        # wrapped at the old width — the closed pane has width 1, which is how
        # reopening used to turn every line into one character per row.
        try:
            width = self.scrollable_content_region.width
        except Exception:
            return
        if width <= 1 or width == self.render_width:
            return
        self.render_width = width
        app = getattr(self, "app", None)
        if app is None or getattr(app, "log_mode", "closed") == "closed":
            return
        try:
            # existing strips were rendered at the old width: force a rebuild
            app._log_dirty = True
            app._filter_due = 0.0
            app.call_after_refresh(app._refresh_log)
        except Exception:
            pass

    def get_selection(self, selection) -> "tuple[str, str] | None":
        lines = self.lines
        if not lines:
            return None
        text = "\n".join(strip.text.rstrip() for strip in lines)
        if not text:
            return None
        return selection.extract(text), "\n"


def card_classes(extra: str = "") -> str:
    return f"card {extra}".strip()


class AirPlayPresenceApp(App[None]):
    """The terminal UI. Runs on the main thread; exits when stop_event is set."""

    TITLE = "AirPlayPresence"

    CSS = f"""
    Screen {{
        background: {SURFACE};
        color: {TEXT};
    }}
    #shell {{
        height: 1fr;
        width: 100%;
    }}
    #header {{
        height: 1;
        padding: 0 1;
        background: #171a21;
    }}
    #app-title {{
        width: auto;
        text-style: bold;
        color: {ACCENT_SOFT};
        padding-right: 1;
    }}
    #header-pills {{
        width: 1fr;
        height: 1;
        overflow: hidden;
    }}
    Pill {{
        width: auto;
        height: 1;
        margin-right: 1;
    }}
    #banner {{
        display: none;
        height: auto;
        padding: 0 1;
        margin: 0 1;
        background: #2a2313;
        border: round {WARN};
        color: {TEXT};
    }}
    #banner.visible {{
        display: block;
    }}
    #banner.tone-error {{
        background: #2b1416;
        border: round {ERR};
    }}
    #banner-text {{
        width: 100%;
        height: auto;
        text-wrap: wrap;
    }}
    #banner-actions {{
        height: auto;
        align-horizontal: right;
    }}
    #banner-start {{
        width: auto;
        height: 1;
        min-width: 0;
        margin: 0;
        padding: 0 1;
        border: none;
        background: {WARN};
        color: #10131a;
        text-style: bold;
    }}
    #banner-start:hover {{
        background: #ffd166;
    }}
    #body {{
        height: 1fr;
        width: 100%;
    }}
    #main {{
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }}
    #hero {{
        height: auto;
        width: 100%;
        background: {CARD_BG};
        border: round {LINE};
        padding: 1 2;
        align-horizontal: center;
    }}
    #hero-inner {{
        width: 80;
        height: auto;
    }}
    #hero-badge {{
        width: 100%;
        height: 1;
        text-align: center;
    }}
    #hero-title {{
        width: 100%;
        height: auto;
        text-align: center;
        text-style: bold;
        color: {TEXT};
    }}
    #hero-artist {{
        width: 100%;
        height: auto;
        text-align: center;
        color: {DIM};
        padding-bottom: 1;
    }}
    #hero-bar {{
        width: 100%;
        height: 1;
    }}
    #hero-times {{
        width: 100%;
        height: 1;
    }}
    #hero-elapsed, #hero-remaining, #hero-total {{
        height: 1;
        color: {DIM};
    }}
    #hero-elapsed {{
        width: 1fr;
        text-align: left;
    }}
    #hero-remaining {{
        width: 1fr;
        text-align: center;
        color: {FAINT};
    }}
    #hero-total {{
        width: 1fr;
        text-align: right;
    }}
    #hero-note {{
        width: 100%;
        height: auto;
        text-align: center;
        color: {FAINT};
        padding-top: 1;
    }}
    #cards {{
        height: auto;
        width: 100%;
        padding-top: 1;
    }}
    .card {{
        width: 1fr;
        height: auto;
        background: {CARD_BG};
        border: round {LINE};
        padding: 0 1;
        margin-right: 1;
    }}
    .card.last {{
        margin-right: 0;
    }}
    .card-title {{
        width: 100%;
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
    }}
    #logpane {{
        display: none;
        width: 50%;
        height: 1fr;
        background: #10131a;
        border-left: solid {LINE};
    }}
    Screen.logs-split #logpane {{
        display: block;
        width: 50%;
    }}
    Screen.logs-full #logpane {{
        display: block;
        width: 100%;
        border-left: none;
    }}
    #logbar {{
        height: 1;
        padding: 0 1;
        background: #171a21;
    }}
    #log-title {{
        width: auto;
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
        padding-right: 1;
    }}
    #log-level {{
        width: 18;
        height: 1;
        min-width: 10;
        border: none;
        background: #222838;
        color: {TEXT};
        padding: 0 1;
    }}
    #log-level:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}
    #log-search {{
        width: 1fr;
        min-width: 8;
        height: 1;
        border: none;
        background: #10131a;
        padding: 0 1;
    }}
    #log-search:focus {{
        background: #171a21;
        border: none;
    }}
    #logbar Button {{
        height: 1;
        min-width: 0;
        border: none;
        background: #222838;
        color: {TEXT};
        margin-left: 1;
        padding: 0 1;
    }}
    #logbar Button:hover {{
        background: {ACCENT};
    }}
    #logbar Button.on {{
        background: {ACCENT};
        color: #ffffff;
        text-style: bold;
    }}
    #log-view {{
        height: 1fr;
        width: 100%;
        padding: 0 1;
        background: #10131a;
        scrollbar-color: {LINE};
        scrollbar-background: #10131a;
    }}
    #log-hint {{
        height: 1;
        padding: 0 1;
        color: {FAINT};
        background: #171a21;
    }}
    #actions {{
        height: 1;
        padding: 0 1;
        background: #171a21;
    }}
    #actions Button {{
        height: 1;
        min-width: 0;
        border: none;
        margin-right: 1;
        padding: 0 1;
        background: #222838;
        color: {TEXT};
    }}
    #actions Button:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}
    #actions Button.primary {{
        background: {ACCENT};
        color: #ffffff;
        text-style: bold;
    }}
    #actions #btn-log.unread {{
        background: {WARN};
        color: #10131a;
        text-style: bold;
    }}
    #actions #btn-quit:hover {{
        background: {ERR};
    }}
    #action-hint {{
        width: 1fr;
        height: 1;
        text-align: right;
        color: {FAINT};
        padding-right: 1;
    }}
    Screen.compact #cards {{
        layout: vertical;
    }}
    Screen.compact .card {{
        width: 100%;
        margin-right: 0;
        margin-bottom: 1;
    }}
    Screen.compact #action-hint {{
        display: none;
    }}

    /* ---- art cache modal ---- */
    CoverArtCacheScreen {{
        align: center middle;
    }}
    #cache-dialog {{
        width: 94%;
        max-width: 120;
        height: 90%;
        background: {CARD_BG};
        border: round {ACCENT};
        padding: 1 2;
    }}
    #cache-title {{
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
    }}
    #cache-sub {{
        height: auto;
        color: {DIM};
        padding-bottom: 1;
    }}
    #cache-dialog .card {{
        width: 100%;
        margin: 0 0 1 0;
        border: round {LINE};
    }}
    #cache-table-card {{
        height: 1fr;
        min-height: 6;
    }}
    #cache-table {{
        height: 1fr;
        min-height: 3;
    }}
    #cache-actions {{
        height: 1;
    }}
    #cache-actions Button {{
        height: 1;
        min-width: 0;
        border: none;
        margin-right: 1;
        padding: 0 2;
        background: #222838;
        color: {TEXT};
    }}
    #cache-actions Button:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}

    /* ---- custom presence modal ---- */
    IdlePresenceScreen {{
        align: center middle;
    }}
    #idle-dialog {{
        width: 94%;
        max-width: 110;
        height: 90%;
        background: {CARD_BG};
        border: round {ACCENT};
        padding: 1 2;
    }}
    #idle-title {{
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
    }}
    #idle-sub {{
        height: auto;
        color: {DIM};
        padding-bottom: 1;
    }}
    #idle-dialog .card {{
        width: 100%;
        margin: 0 0 1 0;
        border: round {LINE};
    }}
    #idle-dialog .field-label {{
        height: 1;
        color: {DIM};
        padding: 0 1;
    }}
    #idle-dialog Input, #idle-dialog Select {{
        margin: 0 0 1 0;
    }}
    #idle-image-status {{
        height: auto;
        color: {DIM};
        padding: 0 1 1 1;
    }}
    #idle-actions {{
        height: 1;
    }}
    #idle-actions Button {{
        height: 1;
        min-width: 0;
        border: none;
        margin-right: 1;
        padding: 0 2;
        background: #222838;
        color: {TEXT};
    }}
    #idle-actions Button:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}

    /* ---- custom buttons modal ---- */
    CustomButtonsScreen {{
        align: center middle;
    }}
    #buttons-dialog {{
        width: 94%;
        max-width: 110;
        height: 90%;
        background: {CARD_BG};
        border: round {ACCENT};
        padding: 1 2;
    }}
    #buttons-title {{
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
    }}
    #buttons-sub {{
        height: auto;
        color: {DIM};
        padding-bottom: 1;
    }}
    #buttons-dialog .card {{
        width: 100%;
        margin: 0 0 1 0;
        border: round {LINE};
    }}
    #buttons-dialog .field-label {{
        height: 1;
        color: {DIM};
        padding: 0 1;
    }}
    #buttons-dialog Input {{
        margin: 0 0 1 0;
    }}
    .button-status {{
        height: auto;
        color: {DIM};
        padding: 0 1 1 1;
    }}
    #buttons-actions {{
        height: 1;
    }}
    #buttons-actions Button {{
        height: 1;
        min-width: 0;
        border: none;
        margin-right: 1;
        padding: 0 2;
        background: #222838;
        color: {TEXT};
    }}
    #buttons-actions Button:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}

    /* ---- presence lines & member list modal ---- */
    PresenceConfigScreen {{
        align: center middle;
    }}
    #presence-dialog {{
        width: 94%;
        max-width: 110;
        height: 90%;
        background: {CARD_BG};
        border: round {ACCENT};
        padding: 1 2;
    }}
    #presence-title {{
        height: 1;
        text-style: bold;
        color: {ACCENT_SOFT};
    }}
    #presence-sub {{
        height: auto;
        color: {DIM};
        padding-bottom: 1;
    }}
    #presence-dialog .card {{
        width: 100%;
        margin: 0 0 1 0;
        border: round {LINE};
    }}
    #presence-dialog .field-label {{
        height: 1;
        color: {DIM};
        padding: 0 1;
    }}
    #presence-dialog .field-label.dimmed {{
        color: {FAINT};
    }}
    #presence-dialog Input, #presence-dialog Select {{
        margin: 0 0 1 0;
    }}
    #presence-dialog .custom-input {{
        margin: 0 0 1 2;
    }}
    #pres-preview {{
        height: auto;
        color: {DIM};
        padding: 0 1 1 1;
    }}
    #pres-rot-list {{
        height: auto;
        margin: 0 0 1 0;
    }}
    .rot-row {{
        height: 3;
        align-vertical: middle;
        padding: 0 1;
        margin-bottom: 1;
        background: #1b202c;
        border: round {LINE};
    }}
    .rot-row.off {{
        background: {SURFACE};
    }}
    .rot-cb {{
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
        background: transparent;
        color: {TEXT};
    }}
    .rot-row.off .rot-cb {{
        color: {FAINT};
    }}
    .rot-live {{
        width: auto;
        height: 1;
        padding: 0 1;
        color: {OK};
        text-style: bold;
    }}
    .rot-btn {{
        width: 5;
        height: 1;
        min-width: 3;
        border: none;
        margin-left: 1;
        padding: 0 1;
        background: #222838;
        color: {TEXT};
    }}
    .rot-btn:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}
    #presence-actions {{
        height: 1;
    }}
    #presence-actions Button {{
        height: 1;
        min-width: 0;
        border: none;
        margin-right: 1;
        padding: 0 2;
        background: #222838;
        color: {TEXT};
    }}
    #presence-actions Button:hover {{
        background: {ACCENT};
        color: #ffffff;
    }}
    """

    BINDINGS = [
        Binding("q", "quit_app", "Quit", show=False),
        Binding("d", "detach_ui", "Detach", show=False),
        Binding("l", "toggle_logs", "Logs", show=False),
        Binding("p", "presence_config", "Presence", show=False),
        Binding("c", "art_cache", "Art cache", show=False),
        Binding("i", "idle_presence", "Idle presence", show=False),
        Binding("b", "custom_buttons", "Buttons", show=False),
        Binding("w", "web_ui", "Web UI", show=False),
        Binding("x", "stop_webui", "Stop web UI", show=False),
        Binding("a", "approve_discord", "Start Discord", show=False),
        Binding("f", "toggle_full", "Fullscreen logs", show=False),
        Binding("y", "copy_selection", "Copy selection", show=False),
        Binding("Y", "copy_visible", "Copy visible log", show=False),
        Binding("g", "log_top", "Log top", show=False),
        Binding("G", "log_bottom", "Log follow", show=False),
        Binding("slash", "search_logs", "Search logs", show=False),
        Binding("escape", "escape", "Close", show=False),
    ]

    def __init__(self, ctx: UiContext) -> None:
        super().__init__()
        self.ctx = ctx
        # Textual swallows unhandled exceptions (it records them and exits the
        # app); keep one so __main__ can fall back to the plain supervision
        # loop instead of letting the process quietly disappear.
        self.fatal_error: BaseException | None = None
        self.log_mode = "closed"  # closed | split | full
        self.log_follow = True
        self.log_wrap = True
        self.log_level = "all"
        self.log_query = ""
        self._log_lines: list = []  # mirror of the ring for filter/copy
        self._log_seq = 0
        self._log_dirty = True
        self._filter_due = 0.0
        self._last_write = 0.0
        self._seen_trouble = 0
        self._tunnel_was_ready = False
        self._compact: bool | None = None
        self._buttons_sig: tuple | None = None
        self._banner_sig: tuple | None = None
        self._statics: dict[str, str] = {}
        self._ready_seen_gen = -1
        self._exit_requested = False
        self.detached = False
        self.quit_requested = False

    # ------------------------------------------------------------------ view
    def compose(self) -> ComposeResult:
        with Vertical(id="shell"):
            with Horizontal(id="header"):
                yield Label("◆ AirPlayPresence", id="app-title")
                with Horizontal(id="header-pills"):
                    yield Pill("uxplay", id="pill-uxplay")
                    yield Pill("tunnel", id="pill-tunnel")
                    yield Pill("discord", id="pill-discord")
                    yield Pill("mpris", id="pill-mpris")
                    yield Pill("web", id="pill-web")
            with Vertical(id="banner"):
                yield Static("", id="banner-text")
                with Horizontal(id="banner-actions"):
                    yield Button("Start Discord", id="banner-start", variant="warning")
            with Horizontal(id="body"):
                with VerticalScroll(id="main"):
                    with Vertical(id="hero"):
                        with Vertical(id="hero-inner"):
                            yield Static("", id="hero-badge")
                            yield Label("", id="hero-title")
                            yield Label("", id="hero-artist")
                            yield ProgressBlock(id="hero-bar")
                            with Horizontal(id="hero-times"):
                                yield Static("-:--", id="hero-elapsed")
                                yield Static("", id="hero-remaining")
                                yield Static("-:--", id="hero-total")
                            yield Static("", id="hero-note")
                    with Horizontal(id="cards"):
                        with Vertical(classes=card_classes(), id="card-discord"):
                            yield Label("Discord presence", classes="card-title")
                            yield KeyValuePanel(id="rows-discord")
                        with Vertical(classes="card last", id="card-session"):
                            yield Label("Session & services", classes="card-title")
                            yield KeyValuePanel(id="rows-session")
                with Vertical(id="logpane"):
                    with Horizontal(id="logbar"):
                        yield Label("Logs", id="log-title")
                        yield Button("All levels", id="log-level")
                        yield Input(placeholder="filter…", id="log-search")
                        yield Button("Follow", id="log-follow", classes="on")
                        yield Button("Wrap", id="log-wrap")
                        yield Button("Copy", id="log-copy")
                        yield Button("Clear", id="log-clear")
                        yield Button("Full", id="log-full")
                    yield LogView(
                        id="log-view",
                        max_lines=self.ctx.ring.capacity,
                        min_width=1,
                        wrap=False,
                        markup=False,
                        highlight=False,
                        auto_scroll=False,
                    )
                    yield Static("", id="log-hint")
            with Horizontal(id="actions"):
                yield Button("L  Logs", id="btn-log")
                yield Button("P  Presence", id="btn-presence")
                yield Button("C  Art cache", id="btn-art")
                yield Button("I  Idle", id="btn-idle")
                yield Button("B  Buttons", id="btn-buttons")
                yield Button("W  Launch web UI", id="btn-web")
                yield Button("X  Stop web UI", id="btn-web-stop")
                yield Button("A  Start Discord", id="btn-approve", variant="warning")
                yield Button("D  Detach", id="btn-detach")
                yield Button("Q  Quit", id="btn-quit")
                yield Static("", id="action-hint")

    # ----------------------------------------------------------------- mount
    def on_mount(self) -> None:
        self._apply_layout()
        self._rebuild_log()
        self._sync_log_buttons()
        self.set_interval(TUI_TICK, self._tick)
        # the very first frame should already be in sync
        self._refresh_all()
        log.debug("terminal UI started (textual %s)", _textual_version())

    def _handle_exception(self, error: Exception) -> None:
        self.fatal_error = error
        super()._handle_exception(error)

    def on_unmount(self) -> None:
        # Intentionally does NOT set stop_event: a mid-run crash must leave the
        # supervisor able to fall back to the plain log loop. Clean quits set
        # it in _quit_now(); the loser paths are covered by main()'s finally.
        log.debug("terminal UI unmounted")

    # ------------------------------------------------------------- tick loop
    def _tick(self) -> None:
        if self.ctx.on_tick is not None:
            try:
                self.ctx.on_tick()
            except Exception:
                log.exception("supervision tick failed")
        if self.ctx.stop_event is not None and self.ctx.stop_event.is_set():
            self._quit_now()
            return
        try:
            self._refresh_all()
        except Exception:
            # a rendering hiccup must never take the whole program down
            log.exception("terminal UI refresh failed")

    def _refresh_all(self) -> None:
        self._apply_layout()
        self._refresh_header()
        self._refresh_banner()
        self._refresh_hero()
        self._refresh_cards()
        self._refresh_actions()
        self._refresh_log()
        if self.log_mode != "closed":
            self._sync_log_hint()

    def _quit_now(self) -> None:
        if self._exit_requested:
            return
        self._exit_requested = True
        if self.ctx.stop_event is not None:
            self.ctx.stop_event.set()
        self.exit()

    # --------------------------------------------------------------- helpers
    @property
    def bridge(self):
        return self.ctx.bridge

    @property
    def gated(self) -> bool:
        return bool(getattr(self.bridge, "gate_required", False)) and not self.bridge.activated

    @property
    def idle_enabled(self) -> bool:
        config = self.ctx.idle_config
        try:
            return bool(config.get().get("enabled")) if config is not None else False
        except Exception:
            return False

    def _set(self, selector: str, value: str) -> None:
        text = str(value)
        if self._statics.get(selector) == text:
            return
        self._statics[selector] = text
        try:
            self.query_one(selector, Static).update(text)
        except Exception:
            self._statics.pop(selector, None)

    def _set_rich(self, selector: str, text: str, style: str = "") -> None:
        key = f"{style}\x00{text}"
        if self._statics.get(selector) == key:
            return
        self._statics[selector] = key
        try:
            self.query_one(selector, Static).update(Text(text, style=style))
        except Exception:
            self._statics.pop(selector, None)

    # ---------------------------------------------------------------- header
    def _refresh_header(self) -> None:
        uxplay = self.ctx.uxplay
        proc = uxplay[0] if uxplay else None
        ux = self.query_one("#pill-uxplay", Pill)
        if proc is None:
            ux.set("off (--no-uxplay)", "dim")
        elif proc.poll() is None:
            if getattr(proc, "is_embedded", False):
                ux.set(f"embedded ({proc.pid})", "ok")
            else:
                ux.set(f"pid {proc.pid}", "ok")
        else:
            ux.set("exited", "error")

        tunnel = self.ctx.tunnel.snapshot()
        status = tunnel["status"]
        tone = "dim"
        if not tunnel["enabled"]:
            label, tone = "off (--no-tunnel)", "dim"
        elif status == "ready":
            label, tone = "ready", "ok"
        elif status in TUNNEL_ERROR_STATES:
            label, tone = status, "error"
        elif status == "disabled":
            label = "off"
        else:
            label, tone = status, "warn"
        self.query_one("#pill-tunnel", Pill).set(label, tone)

        bridge = self.bridge
        dstatus = getattr(bridge, "status", "connected" if bridge.connected else "connecting")
        dtone = {
            "dry-run": "accent",
            "connected": "ok",
            "waiting for tunnel": "warn",
            "connecting": "warn",
            "reconnecting": "warn",
            "rejected client ID": "error",
        }.get(dstatus, "dim")
        if self.gated:
            dstatus, dtone = (
                ("fallback", "warn")
                if getattr(bridge, "ipc_open", False)
                else ("on hold", "warn")
            )
        self.query_one("#pill-discord", Pill).set(dstatus, dtone)

        mpris = self.ctx.mpris
        if mpris is None:
            self.query_one("#pill-mpris", Pill).set("off", "dim")
        elif getattr(mpris, "is_connected", False):
            self.query_one("#pill-mpris", Pill).set("ready", "ok")
        else:
            self.query_one("#pill-mpris", Pill).set("unavailable", "warn")

        webui = self.ctx.webui
        if webui is None or not getattr(webui, "enabled", True):
            self.query_one("#pill-web", Pill).set("off", "dim")
        elif webui.running:
            self.query_one("#pill-web", Pill).set(str(webui.port), "ok")
        else:
            self.query_one("#pill-web", Pill).set("idle", "dim")

    # ---------------------------------------------------------------- banner
    def _refresh_banner(self) -> None:
        tunnel = self.ctx.tunnel.snapshot()
        status = tunnel["status"]
        ready = bool(tunnel["ready"])
        gated = self.gated
        button_visible = False
        tone = "warn"
        text: str
        if gated:
            if status == "cloudflared not found":
                tone = "error"
                text = (
                    "cloudflared was not found, so local cover art cannot be served. "
                    "Discord presence is on hold — install cloudflared, or start without it."
                )
            elif status in TUNNEL_ERROR_STATES:
                tone = "error"
                text = (
                    f"The cover-art tunnel could not start ({status}). "
                    "Discord presence is on hold until you start it without the tunnel."
                )
            elif status == "restarting":
                text = "The cover-art tunnel is restarting. Discord presence is waiting for it to come back."
            elif status == "probing":
                text = "Tunnel address found — waiting for it to become reachable before publishing to Discord."
            else:
                text = "Starting the cover-art tunnel… Discord presence will begin as soon as it is ready."
            if self.idle_enabled:
                text += " A custom presence is already live on Discord."
            button_visible = True
        elif tunnel["enabled"] and self.bridge.activated and not ready and status not in ("disabled",):
            tone = "warn"
            text = (
                f"Cover-art tunnel {status}. Discord presence stays active; "
                "new covers may fall back to the search sources until it reconnects."
            )
        elif not tunnel["enabled"]:
            text = ""
        else:
            text = ""

        visible = bool(text)
        signature = (visible, tone, text if visible else "", button_visible)
        if signature != self._banner_sig:
            self._banner_sig = signature
            banner = self.query_one("#banner")
            banner.set_class(visible, "visible")
            banner.set_class(tone == "error", "tone-error")
            self.query_one("#banner-text", Static).update(Text(text, style=TEXT))
            self.query_one("#banner-start", Button).display = button_visible

        # one-shot notifications on tunnel transitions
        generation = int(tunnel.get("generation") or 0)
        if ready and generation != self._ready_seen_gen:
            self._ready_seen_gen = generation
            if gated or self.bridge.activated:
                self.notify("Cover-art tunnel ready — serving local cover art", timeout=4)
        if self._tunnel_was_ready and not ready and tunnel["enabled"]:
            self.notify(
                f"Cover-art tunnel lost ({status}) — presence stays active",
                severity="warning",
                timeout=5,
            )
        self._tunnel_was_ready = ready

    # ------------------------------------------------------------------ hero
    def _refresh_hero(self) -> None:
        snap = self.ctx.state.snapshot()
        playing = bool(snap.get("playing"))
        paused = bool(snap.get("paused"))
        has_track = bool(snap.get("title"))
        if paused:
            self._set_rich("#hero-badge", "❙❙  PAUSED", f"bold {WARN}")
        elif playing and has_track:
            self._set_rich("#hero-badge", "●  NOW PLAYING", f"bold {OK}")
        else:
            self._set_rich("#hero-badge", "○  IDLE", f"bold {FAINT}")

        title = snap.get("title") or "Nothing playing"
        self._set_rich("#hero-title", title, f"bold {TEXT}")
        artist = snap.get("artist") or ""
        album = snap.get("album") or ""
        subtitle = " · ".join(part for part in (artist, album) if part)
        if not subtitle:
            subtitle = (
                "Waiting for an AirPlay stream — pick this server on your device."
                if not has_track
                else ""
            )
        self._set_rich("#hero-artist", subtitle, DIM)

        position = snap.get("position")
        duration = snap.get("duration")
        bar = self.query_one("#hero-bar", ProgressBlock)
        bar.set_progress(position, duration, paused=paused, idle=not duration or not has_track)
        self._set("#hero-elapsed", fmt_time(position) if duration else "-:--")
        if duration and position is not None:
            remaining = max(0.0, duration - position)
            self._set("#hero-remaining", f"-{fmt_time(remaining)}")
            self._set("#hero-total", fmt_time(duration))
        else:
            self._set("#hero-remaining", "")
            self._set("#hero-total", "-:--" if not duration else fmt_time(duration))

        notes: list[str] = []
        if has_track and self.gated:
            if str(snap.get("mode") or "").startswith("fallback:") and self.idle_enabled:
                notes.append("music staged — custom presence is live until the tunnel is ready")
            else:
                notes.append("staged — Discord presence starts once the tunnel is ready")
        line = snap.get("status_line")
        if line:
            notes.append(f"member list: {line}")
        if self.ctx.dry_run:
            notes.append("dry-run — payloads are logged, not sent")
        self._set("#hero-note", "   ·   ".join(notes))

    # ----------------------------------------------------------------- cards
    def _refresh_cards(self) -> None:
        snap = self.ctx.state.snapshot()
        payload = self.ctx.state.payload() or {}
        mode = str(snap.get("mode") or "cleared")
        fallback_payload = self.ctx.state.idle_payload() or {}
        fallback = mode.startswith("fallback:") and bool(fallback_payload)
        if fallback:
            payload = fallback_payload
        bridge = self.bridge
        gated = self.gated

        if fallback:
            label = mode.split(":", 1)[1].replace("-", " ").upper()
            pstate_text, pstate_style = f"CUSTOM · {label}", f"bold {WARN}"
        elif gated:
            pstate_text, pstate_style = "STAGED (awaiting tunnel)", f"bold {WARN}"
        elif self.ctx.dry_run:
            pstate_text, pstate_style = "DRY-RUN", f"bold {ACCENT_SOFT}"
        elif payload:
            pstate_text, pstate_style = "LIVE", f"bold {OK}"
        else:
            pstate_text, pstate_style = "CLEARED", f"dim {FAINT}"

        timer = "none"
        if payload.get("start"):
            timer = f"start {payload['start']}"
            end = payload.get("end")
            if end:
                timer += f" → end {end}"
                remaining = end - int(time.time())
                if remaining > 0:
                    timer += f" ({remaining}s left)"
                else:
                    timer += " (ended)"

        cover = payload.get("large_image") or ""
        if cover:
            cover_text = _short_url(cover, 58)
        elif fallback:
            cover_text = "none (set an image with I)"
        else:
            cover_text = "none (search sources may fill it in)"

        rows_discord: list[tuple[str, str, str | None]] = [
            ("state", pstate_text, pstate_style),
            ("line 1 · name", str(payload.get("name") or "-"), None),
            ("line 2 · details", str(payload.get("details") or "-"), None),
            ("line 3 · state", str(payload.get("state") or "-"), None),
            ("line 4 · image text", str(payload.get("large_text") or "-"), None),
            ("cover", cover_text, None),
            ("buttons", self._buttons_summary(payload), None),
            ("timer", timer, None),
            ("last send", fmt_ago(bridge.last_send_age), None),
            ("member list", str(snap.get("status_line") or "-"), None),
        ]
        self.query_one("#rows-discord", KeyValuePanel).set_rows(rows_discord)

        uxplay = self.ctx.uxplay
        proc = uxplay[0] if uxplay else None
        if proc is None:
            ux_text, ux_style = "disabled (--no-uxplay)", f"dim {FAINT}"
        elif proc.poll() is None:
            if getattr(proc, "is_embedded", False):
                ux_text, ux_style = f"embedded (pid {proc.pid})", OK
            else:
                ux_text, ux_style = f"running (pid {proc.pid})", OK
        else:
            ux_text, ux_style = f"terminated (code {proc.returncode})", ERR

        tunnel = self.ctx.tunnel.snapshot()
        if not tunnel["enabled"]:
            tun_text, tun_style = "disabled (--no-tunnel)", f"dim {FAINT}"
        elif tunnel["url"]:
            # the full URL (copyable) lives in the art-cache submenu
            host = str(tunnel["url"]).split("://", 1)[-1]
            tun_text, tun_style = f"{tunnel['status']} · {_short_url(host, 38)}", OK
        else:
            tun_text = tunnel["status"]
            tun_style = ERR if tunnel["status"] in TUNNEL_ERROR_STATES else WARN

        dstatus = getattr(bridge, "status", "connected" if bridge.connected else "connecting")
        if gated:
            if getattr(bridge, "ipc_open", False):
                d_text = "custom presence live · music on hold"
            else:
                d_text = "on hold — awaiting tunnel or approval"
            d_style = WARN
        else:
            d_text = dstatus
            d_style = OK if bridge.connected else WARN
            reason = getattr(bridge, "activation_reason", None)
            if bridge.connected and reason:
                d_text = f"{dstatus} ({reason})"

        mpris = self.ctx.mpris
        if mpris is None:
            mp_text, mp_style = "disabled (--no-mpris)", f"dim {FAINT}"
        elif getattr(mpris, "is_connected", False):
            mp_text, mp_style = "connected", OK
        else:
            mp_text, mp_style = "unavailable", WARN

        webui = self.ctx.webui
        if webui is None or not getattr(webui, "enabled", True):
            web_text, web_style = "disabled (--no-ui)", f"dim {FAINT}"
        elif webui.running:
            web_text, web_style = f"{webui.url}  (X stops it)", OK
        elif webui.last_error:
            web_text, web_style = f"failed: {webui.last_error}", ERR
        else:
            web_text, web_style = "stopped — press W to launch", DIM

        idle_config = self.ctx.idle_config
        idle_cfg: dict = idle_config.get() if idle_config is not None else {}
        if not idle_cfg:
            idle_text, idle_style = "disabled (no file)", f"dim {FAINT}"
        elif idle_cfg.get("enabled"):
            idle_text = f"enabled · {idle_cfg.get('activity_type', 'listening')}"
            idle_style = OK
        else:
            idle_text, idle_style = "disabled — press I to set up", DIM

        buttons_text, buttons_style = self._buttons_status()
        presence_text, presence_style = self._presence_status()

        rows_session: list[tuple[str, str, str | None]] = [
            ("uxplay", ux_text, ux_style),
            ("tunnel", tun_text, tun_style),
            ("discord", d_text, d_style),
            ("mpris", mp_text, mp_style),
            ("web ui", web_text, web_style),
            ("presence lines", presence_text, presence_style),
            ("idle presence", idle_text, idle_style),
            ("custom buttons", buttons_text, buttons_style),
            ("cover file", self._cover_summary(), None),
            ("cover path", str(self.ctx.cover_path), f"dim {FAINT}"),
            ("config", str(self.ctx.config_path), f"dim {FAINT}"),
            (
                "idle file",
                str(idle_config.path) if idle_config is not None else "-",
                f"dim {FAINT}",
            ),
        ]
        self.query_one("#rows-session", KeyValuePanel).set_rows(rows_session)

    def _presence_mapping(self) -> dict:
        config = self.ctx.config
        if config is None:
            return {}
        try:
            return config.get()
        except Exception:
            return {}

    def _presence_status(self) -> "tuple[str, str]":
        mapping = self._presence_mapping()
        if not mapping:
            return "unavailable (no config)", f"dim {FAINT}"
        if mapping.get("status_rotation"):
            order = mapping.get("status_rotation_order") or []
            interval = mapping.get("status_rotation_interval", 30)
            if order:
                return f"rotating {interval}s ({' → '.join(order)}) · P edits", OK
            return f"rotation on (no lines checked) · P edits", WARN
        display = mapping.get("status_display") or "state"
        return f"member list: {display} — press P to edit", DIM

    def _buttons_summary(self, payload: dict) -> str:
        buttons = payload.get("buttons") or []
        if not buttons:
            return "-"
        parts = []
        for button in buttons[:2]:
            label = str(button.get("label") or "?")
            url = _short_url(str(button.get("url") or ""), 34)
            parts.append(f"{label} → {url}")
        return "  ·  ".join(parts)

    def _buttons_status(self) -> "tuple[str, str]":
        mapping = self._presence_mapping()
        if not mapping:
            return "unavailable (no config)", f"dim {FAINT}"
        if not mapping.get("buttons_enabled"):
            return "disabled — press B to set up", DIM
        count = sum(1 for slot in mapping.get("buttons") or [] if slot.get("enabled"))
        scopes = []
        if mapping.get("buttons_on_music"):
            scopes.append("music")
        if mapping.get("buttons_on_idle"):
            scopes.append("idle")
        scope_text = " + ".join(scopes) if scopes else "no scope selected"
        style = OK if count else WARN
        return f"enabled · {count} button(s) · {scope_text}", style

    def _cover_summary(self) -> str:
        local_art = self.ctx.local_art
        if local_art is not None:
            info = local_art.cover_info()
            if not info["exists"]:
                return "missing"
            if info["empty"]:
                return "empty (in-memory)" if info.get("source") == "memory" else f"empty ({Path(self.ctx.cover_path).name})"
            kind = "valid JPEG" if info["valid"] else "placeholder / wrong format"
            return f"{info['size']} bytes, {kind}, changed {fmt_ago(info['age'])}"
        return describe_cover(Path(self.ctx.cover_path))

    # --------------------------------------------------------------- actions
    def _refresh_actions(self) -> None:
        webui = self.ctx.webui
        web_label = "W  Launch web UI"
        if webui is not None and getattr(webui, "enabled", True) and webui.running:
            web_label = "W  Open web UI"
        if webui is None or not getattr(webui, "enabled", True):
            web_label = "W  Web UI off"

        trouble = self.ctx.ring.trouble_total()
        unread = max(0, trouble - self._seen_trouble)
        log_label = "L  Hide logs" if self.log_mode != "closed" else "L  Logs"
        if unread and self.log_mode == "closed":
            log_label = f"L  Logs ({unread})"

        approve_label = "A  Start Discord"
        approve_visible = self.gated
        detach_visible = bool(self.ctx.detachable)
        web_running = bool(webui is not None and getattr(webui, "enabled", True) and webui.running)
        if detach_visible:
            hint = "L logs · P presence · C art cache · I idle · B buttons · W web UI · D detach · Q quit"
        else:
            hint = "L logs · P presence · C art cache · I idle · B buttons · W web UI · Q quit"
        if self.log_mode != "closed":
            hint = "↑↓ scroll · drag select + y copy · Y copy all · G follow · F full · L close"

        signature = (
            log_label, web_label, approve_label, approve_visible,
            unread > 0, hint, web_running, detach_visible,
        )
        if signature == self._buttons_sig:
            return
        self._buttons_sig = signature

        log_btn = self.query_one("#btn-log", Button)
        log_btn.label = log_label
        log_btn.set_class(bool(unread) and self.log_mode == "closed", "unread")
        web_btn = self.query_one("#btn-web", Button)
        web_btn.label = web_label
        web_btn.disabled = not (webui is not None and getattr(webui, "enabled", True))
        self.query_one("#btn-web-stop", Button).display = web_running
        approve = self.query_one("#btn-approve", Button)
        approve.label = approve_label
        approve.display = approve_visible
        self.query_one("#btn-detach", Button).display = detach_visible
        self._set("#action-hint", hint)

    def _set_log_mode(self, mode: str) -> None:
        self.log_mode = mode
        self._apply_layout()
        if mode != "closed":
            self._seen_trouble = self.ctx.ring.trouble_total()
            self._log_dirty = True
            self._filter_due = 0.0
            # the pane was just taken out of display:none — wait for Textual's
            # layout pass so the rebuild renders at the real pane width
            self.call_after_refresh(self._refresh_log)
        self._buttons_sig = None
        self._sync_log_buttons()
        self._refresh_actions()

    def _effective_mode(self) -> str:
        if self.log_mode == "split" and (self.size.width or 80) < SPLIT_MIN_WIDTH:
            return "full"
        return self.log_mode

    def _base_screen(self):
        """The main screen, not whichever modal is on top of it."""
        stack = self.screen_stack
        return stack[0] if stack else self.screen

    def _apply_layout(self) -> None:
        """Responsive rules: stack cards and fullscreen logs when space is tight."""
        try:
            effective = self._effective_mode()
            main = self.query_one("#main")
            expected_main = effective != "full"
            if main.display != expected_main:
                main.display = expected_main
            base = self._base_screen()
            base.set_class(effective == "split", "logs-split")
            base.set_class(effective == "full", "logs-full")
            self.query_one("#logpane").display = effective != "closed"
            self.query_one("#log-view", RichLog).display = effective != "closed"

            screen_width = self.size.width or 80
            # the main pane is what has to fit the hero and the two cards
            if effective == "split":
                main_width = max(1, screen_width // 2)
            elif effective == "full":
                main_width = screen_width
            else:
                main_width = main.size.width or screen_width
            compact = main_width < TUI_COMPACT_WIDTH
            if compact != self._compact:
                self._compact = compact
                self._base_screen().set_class(compact, "compact")
                self.query_one("#pill-mpris").display = not compact
                self.query_one("#pill-web").display = not compact
                # keep the log toolbar usable on narrow terminals
                self.query_one("#log-wrap", Button).display = not compact
                self.query_one("#log-clear", Button).display = not compact
                self.query_one("#log-title").display = not compact
                self._sync_level_button()

            # a definite width lets the hero column center itself reliably
            self.query_one("#hero-inner").styles.width = min(86, max(24, main_width - 8))
        except Exception:
            # called before the first compose/layout pass is complete
            return

    def on_resize(self, event) -> None:  # noqa: ANN001 - textual event
        self._apply_layout()

    # --------------------------------------------------------------- log pane
    def _line_matches(self, line) -> bool:
        threshold = LEVEL_ORDER.get(self.log_level, 0)
        if threshold and line.levelno < threshold:
            return False
        if self.log_query and self.log_query not in line.formatted.lower():
            return False
        return True

    @staticmethod
    def _style_line(line) -> Text:
        if line.levelno >= logging.ERROR:
            style = f"bold {ERR}"
        elif line.levelno >= logging.WARNING:
            style = WARN
        elif line.levelno >= logging.INFO:
            style = ""
        else:
            style = FAINT
        return Text(line.formatted, style=style)

    def _write_line(self, view: RichLog, line) -> None:
        if not self._line_matches(line):
            return
        view.write(self._style_line(line))

    def _matching_lines(self) -> list:
        """Lines the current level/search filter would show, newest last."""
        return [line for line in self._log_lines if self._line_matches(line)]

    def _log_ready(self, view: "RichLog | None" = None) -> bool:
        """True when the log pane has a real width to render into.

        A hidden pane reports width 0/1; writing then would wrap every line to
        the RichLog `min_width` (1 cell) — the one-character-per-row bug.
        """
        try:
            view = view if view is not None else self.query_one("#log-view", RichLog)
            return view.scrollable_content_region.width > 1
        except Exception:
            return False

    def _rebuild_log(self) -> None:
        """Re-emit the whole ring under the current filter (filter/wrap change)."""
        self._log_dirty = False
        try:
            view = self.query_one("#log-view", RichLog)
        except Exception:
            return
        if not self._log_ready(view):
            # pane just opened/closed: Textual has not laid it out yet. Keep
            # the rebuild pending; LogView.on_resize (or the next tick once the
            # width is real) calls us again.
            self._log_dirty = True
            return
        try:
            # rebuild from the ring: it may hold lines trimmed from our mirror
            self._log_lines = list(self.ctx.ring.snapshot())
            self._log_seq = self._log_lines[-1].seq if self._log_lines else self.ctx.ring.last_seq()
            view.wrap = self.log_wrap
            view.clear()
            for line in self._log_lines:
                self._write_line(view, line)
            view.render_width = view.scrollable_content_region.width
        except Exception:
            log.exception("could not rebuild the log view")
            return
        if self.log_follow:
            self._last_write = time.monotonic()
            view.scroll_end(animate=False)

    def _refresh_log(self) -> None:
        ring = self.ctx.ring
        visible = self.log_mode != "closed" and self._log_ready()
        if not visible:
            new = ring.since(self._log_seq)
            if new:
                self._log_seq = new[-1].seq
                self._log_lines.extend(new)
                limit = max(1, ring.capacity)
                if len(self._log_lines) > limit:
                    del self._log_lines[: len(self._log_lines) - limit]
                self._log_dirty = True
            return
        self._seen_trouble = ring.trouble_total()
        if self._log_dirty:
            # filter/wrap changes are debounced: a full re-emit of a 2000-line
            # ring costs ~200ms, so never do it once per keystroke
            if time.monotonic() >= self._filter_due:
                self._rebuild_log()
            return
        view = self.query_one("#log-view", RichLog)
        new = ring.since(self._log_seq)
        if new:
            self._log_seq = new[-1].seq
            self._log_lines.extend(new)
            limit = max(1, ring.capacity)
            if len(self._log_lines) > limit:
                del self._log_lines[: len(self._log_lines) - limit]
            for line in new:
                self._write_line(view, line)
            self._last_write = time.monotonic()
            if self.log_follow:
                view.scroll_end(animate=False)
        # user scrolled up? stop following (never while a write just landed:
        # the layout pass that grows max_scroll_y runs after this tick)
        if self.log_follow and time.monotonic() - self._last_write > 0.6:
            try:
                if view.scroll_y < view.max_scroll_y - 0.5:
                    self.log_follow = False
                    self._sync_log_buttons()
            except Exception:
                pass

    def _sync_log_hint(self) -> None:
        if self.log_mode == "closed":
            return
        count = len(self._matching_lines())
        follow = "following" if self.log_follow else "paused"
        if self._compact:
            self._set("#log-hint", f"{count} lines · {follow} · y/Y copy · G follow")
            return
        mode = self._effective_mode()
        hint = "F fullscreen" if mode == "split" else "F split"
        self._set(
            "#log-hint",
            f"{count} lines · {follow} · drag select then y, Y copies all · "
            f"G follow · {hint} · L close",
        )

    def _sync_log_buttons(self) -> None:
        try:
            self.query_one("#log-follow", Button).set_class(self.log_follow, "on")
            self.query_one("#log-full", Button).set_class(
                self._effective_mode() == "full", "on"
            )
            self.query_one("#log-wrap", Button).set_class(self.log_wrap, "on")
        except Exception:
            return

    # -------------------------------------------------------------- actions
    def action_detach_ui(self) -> None:
        if not self.ctx.detachable or self._exit_requested:
            return
        self._exit_requested = True
        self.detached = True
        self.exit()

    async def action_quit(self) -> None:
        if self.ctx.detachable:
            self.action_detach_ui()
            return
        await super().action_quit()

    def action_quit_app(self) -> None:
        self.quit_requested = True
        if self.ctx.on_quit is not None:
            try:
                self.ctx.on_quit()
            except Exception:
                log.exception("quit callback failed")
        self._quit_now()

    def action_toggle_logs(self) -> None:
        self._set_log_mode("closed" if self.log_mode != "closed" else "split")

    def action_toggle_full(self) -> None:
        if self.size.width < SPLIT_MIN_WIDTH:
            # no room for a side-by-side split: F is a second on/off toggle
            self._set_log_mode("closed" if self.log_mode != "closed" else "full")
            return
        if self.log_mode == "closed":
            self._set_log_mode("full")
        elif self.log_mode == "split":
            self._set_log_mode("full")
        else:
            self._set_log_mode("split")

    def action_art_cache(self) -> None:
        try:
            self.push_screen(CoverArtCacheScreen(self.ctx))
        except Exception:
            log.exception("could not open the art cache screen")

    def action_presence_config(self) -> None:
        if self.ctx.config is None:
            self.notify("presence settings are unavailable (no config file)", severity="warning")
            return
        try:
            self.push_screen(PresenceConfigScreen(self.ctx))
        except Exception:
            log.exception("could not open the presence settings screen")

    def action_idle_presence(self) -> None:
        if self.ctx.idle_config is None:
            self.notify("custom presence is unavailable (no config file)", severity="warning")
            return
        try:
            self.push_screen(IdlePresenceScreen(self.ctx))
        except Exception:
            log.exception("could not open the custom presence screen")

    def action_custom_buttons(self) -> None:
        if self.ctx.config is None:
            self.notify("custom buttons are unavailable (no config file)", severity="warning")
            return
        try:
            self.push_screen(CustomButtonsScreen(self.ctx))
        except Exception:
            log.exception("could not open the custom buttons screen")

    def action_web_ui(self) -> None:
        webui = self.ctx.webui
        if webui is None or not getattr(webui, "enabled", True):
            self.notify("web UI is disabled (--no-ui)", severity="warning")
            return
        if webui.running:
            if not getattr(webui, "browser_allowed", True):
                self.notify(f"web UI running at {webui.url} (--no-browser)", timeout=3)
            elif webui.open_browser():
                self.notify(f"opened {webui.url}", timeout=2)
            else:
                self.notify(f"could not open {webui.url}", severity="error")
            return
        try:
            url = webui.launch()
        except Exception as exc:
            log.exception("launching the web UI failed")
            self.notify(f"web UI failed: {exc}", severity="error")
            return
        if url:
            suffix = "" if getattr(webui, "browser_allowed", True) else " (browser disabled)"
            self.notify(f"web UI started at {url}{suffix}", timeout=3)
        else:
            self.notify(
                f"web UI could not bind port {webui.port}"
                + (f" ({webui.last_error})" if webui.last_error else ""),
                severity="error",
                timeout=6,
            )

    def action_stop_webui(self) -> None:
        webui = self.ctx.webui
        if webui is None or not webui.running:
            return
        webui.stop()
        self.notify("web UI stopped", timeout=2)

    def action_approve_discord(self) -> None:
        if not self.gated:
            self.notify("Discord presence is already active", timeout=2)
            return
        activate = self.ctx.activate_discord
        if activate is None:
            return
        try:
            if activate("approved in the terminal UI"):
                self.notify("Discord presence enabled without the tunnel", timeout=4)
        except Exception:
            log.exception("approving the Discord gate failed")
        self._banner_sig = None

    def action_toggle_follow(self) -> None:
        self.log_follow = not self.log_follow
        if self.log_follow:
            self.query_one("#log-view", RichLog).scroll_end(animate=False)
        self._sync_log_buttons()
        self._sync_log_hint()

    def action_copy_selection(self) -> None:
        try:
            text = self.screen.get_selected_text()
        except Exception:
            text = None
        if text:
            self._copy(text, "selection")
            return
        self._copy_visible()

    def action_copy_visible(self) -> None:
        self._copy_visible()

    def _copy_visible(self) -> None:
        lines = self._matching_lines()
        if not lines:
            self.notify("no log lines to copy", severity="warning", timeout=2)
            return
        text = "\n".join(line.formatted for line in lines)
        self._copy(text, f"{len(lines)} log lines")

    def _copy(self, text: str, what: str) -> None:
        text = text.rstrip("\n")
        if not text.strip():
            self.notify("nothing to copy", severity="warning", timeout=2)
            return
        if len(text) <= OSC52_MAX_CHARS:
            try:
                self.copy_to_clipboard(text)
            except Exception:
                log.debug("OSC52 copy failed", exc_info=True)
        threading.Thread(
            target=copy_to_system_clipboard, args=(text,), daemon=True, name="clipboard"
        ).start()
        self.notify(f"copied {what} ({len(text)} chars)", timeout=3)

    def action_log_top(self) -> None:
        if self.log_mode == "closed":
            return
        view = self.query_one("#log-view", RichLog)
        self.log_follow = False
        view.scroll_home(animate=False)
        self._sync_log_buttons()
        self._sync_log_hint()

    def action_log_bottom(self) -> None:
        if self.log_mode == "closed":
            return
        self.log_follow = True
        self.query_one("#log-view", RichLog).scroll_end(animate=False)
        self._sync_log_buttons()
        self._sync_log_hint()

    def action_search_logs(self) -> None:
        if self.log_mode == "closed":
            self._set_log_mode("split")
        search = self.query_one("#log-search", Input)
        search.focus()
        search.cursor_position = len(search.value)

    def action_escape(self) -> None:
        search = self.query_one("#log-search", Input)
        if search.has_focus:
            self.set_focus(None)
            if search.value:
                search.value = ""
            return
        if self.log_query:
            self.query_one("#log-search", Input).value = ""
            self.log_query = ""
            self._log_dirty = True
            self._filter_due = 0.0
            self._refresh_log()

    def action_clear_log(self) -> None:
        self.ctx.ring.clear()
        self._log_lines = []
        self._log_seq = self.ctx.ring.last_seq()
        self._seen_trouble = self.ctx.ring.trouble_total()
        view = self.query_one("#log-view", RichLog)
        view.clear()
        self.notify("log view cleared (the --log file is untouched)", timeout=3)

    # --------------------------------------------------------------- events
    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "btn-log":
            self.action_toggle_logs()
        elif button_id == "btn-presence":
            self.action_presence_config()
        elif button_id == "btn-art":
            self.action_art_cache()
        elif button_id == "btn-idle":
            self.action_idle_presence()
        elif button_id == "btn-buttons":
            self.action_custom_buttons()
        elif button_id == "btn-web":
            self.action_web_ui()
        elif button_id == "btn-web-stop":
            self.action_stop_webui()
        elif button_id == "btn-approve" or button_id == "banner-start":
            self.action_approve_discord()
        elif button_id == "btn-detach":
            self.action_detach_ui()
        elif button_id == "btn-quit":
            self.action_quit_app()
        elif button_id == "log-level":
            self.action_cycle_level()
        elif button_id == "log-follow":
            self.action_toggle_follow()
        elif button_id == "log-wrap":
            self.log_wrap = not self.log_wrap
            self.query_one("#log-wrap", Button).set_class(self.log_wrap, "on")
            self._schedule_log_rebuild()
        elif button_id == "log-copy":
            # copies the selection when there is one, the whole filtered log otherwise
            self.action_copy_selection()
        elif button_id == "log-clear":
            self.action_clear_log()
        elif button_id == "log-full":
            self.action_toggle_full()

    def _level_options(self) -> list[str]:
        if self.ctx.verbose:
            return list(LOG_LEVEL_OPTIONS)
        return [level for level in LOG_LEVEL_OPTIONS if level != "debug"]

    def _sync_level_button(self) -> None:
        try:
            self.query_one("#log-level", Button).label = LEVEL_LABELS.get(
                self.log_level, self.log_level
            )
        except Exception:
            return

    def action_cycle_level(self) -> None:
        levels = self._level_options()
        try:
            index = levels.index(self.log_level)
        except ValueError:
            index = 0
        self.log_level = levels[(index + 1) % len(levels)]
        self._sync_level_button()
        self._schedule_log_rebuild()

    def _schedule_log_rebuild(self, delay: float = 0.3) -> None:
        self._log_dirty = True
        self._filter_due = time.monotonic() + delay
        if self.log_mode != "closed":
            self._refresh_log()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "log-search":
            self.log_query = event.value.strip().lower()
            self._schedule_log_rebuild()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "log-search":
            self.set_focus(None)


class PresenceConfigScreen(ModalScreen[None]):
    """Editor for Discord presence lines and member-list display / rotation.

    Mirrors the local web UI's "Discord presence lines" panel and reads/writes
    the same ``PresenceConfig`` store so edits stay in sync in both directions.
    """

    BINDINGS = [
        Binding("escape", "dismiss_screen", "Close", show=False),
        Binding("ctrl+s", "save", "Save", show=False),
    ]

    def __init__(self, ctx: UiContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._rot_order: list[str] = list(STATUS_DISPLAY_OPTIONS)
        self._rot_rows: list[str] = list(STATUS_DISPLAY_OPTIONS)
        self._seen_rev: int = -1
        self._loaded_snapshot: dict | None = None
        self._external_notice: bool = False
        self._live_line: str | None = None

    def _config(self):
        return self.ctx.config

    def _cfg(self) -> dict:
        config = self._config()
        if config is None:
            return dict(DEFAULT_CONFIG)
        try:
            return config.get()
        except Exception:
            return dict(DEFAULT_CONFIG)

    @staticmethod
    def _clean_rot_order(raw) -> list[str]:
        if not isinstance(raw, list):
            return list(STATUS_DISPLAY_OPTIONS)
        return list(dict.fromkeys(v for v in raw if v in STATUS_DISPLAY_OPTIONS))

    @staticmethod
    def _clean_interval(raw) -> int:
        if isinstance(raw, int) and not isinstance(raw, bool):
            return max(ROTATION_MIN_INTERVAL, min(ROTATION_MAX_INTERVAL, raw))
        return 30

    def _compute_rot_rows(self) -> list[str]:
        enabled = [v for v in self._rot_order if v in STATUS_DISPLAY_OPTIONS]
        disabled = [v for v in STATUS_DISPLAY_OPTIONS if v not in enabled]
        return enabled + disabled

    def compose(self) -> ComposeResult:
        cfg = self._cfg()
        self._rot_order = self._clean_rot_order(cfg.get("status_rotation_order"))
        self._rot_rows = self._compute_rot_rows()
        display_val = cfg.get("status_display")
        if display_val not in STATUS_DISPLAY_OPTIONS:
            display_val = "state"
        rot_enabled = bool(cfg.get("status_rotation"))
        interval = self._clean_interval(cfg.get("status_rotation_interval"))

        with VerticalScroll(id="presence-dialog"):
            yield Label("Discord presence lines & member list", id="presence-title")
            yield Static("", id="presence-sub")
            with Vertical(classes="card"):
                yield Label("Presence lines", classes="card-title")
                for slot, label in PRESENCE_SLOT_LABELS:
                    sel_val, custom_val = _split_slot_source(cfg.get(slot))
                    yield Label(label, classes="field-label")
                    yield Select(
                        list(PRESENCE_FIELD_OPTIONS),
                        value=sel_val,
                        allow_blank=False,
                        id=f"pres-slot-{slot}",
                    )
                    yield Input(
                        value=custom_val,
                        placeholder="Custom text",
                        max_length=FIELD_LIMIT,
                        id=f"pres-custom-{slot}",
                        classes="custom-input",
                    )
                yield Static("", id="pres-preview")
            with Vertical(classes="card"):
                yield Label("Member list", classes="card-title")
                yield Label(
                    "Member list shows",
                    classes="field-label",
                    id="pres-status-display-label",
                )
                yield Select(
                    list(STATUS_DISPLAY_CHOICES),
                    value=display_val,
                    allow_blank=False,
                    id="pres-status-display",
                )
                yield Checkbox(
                    "Rotate member-list line",
                    value=rot_enabled,
                    id="pres-rot-enable",
                )
                yield Label(
                    "Rotation order (checked lines cycle top-to-bottom)",
                    classes="field-label",
                )
                with Vertical(id="pres-rot-list"):
                    for index in range(len(STATUS_DISPLAY_OPTIONS)):
                        with Horizontal(classes="rot-row", id=f"pres-rot-row-{index}"):
                            yield Checkbox("", id=f"pres-rot-cb-{index}", classes="rot-cb")
                            yield Static("", id=f"pres-rot-live-{index}", classes="rot-live")
                            yield Button("↑", id=f"pres-rot-up-{index}", classes="rot-btn")
                            yield Button("↓", id=f"pres-rot-down-{index}", classes="rot-btn")
                yield Label("Rotate every", classes="field-label")
                yield Select(
                    _rotation_interval_options(interval),
                    value=interval,
                    allow_blank=False,
                    id="pres-rot-interval",
                )
            with Horizontal(id="presence-actions"):
                yield Button("Save", id="pres-save", variant="primary")
                yield Button("Reload", id="pres-reload")
                yield Button("Close", id="pres-close")

    def on_mount(self) -> None:
        config = self._config()
        self._seen_rev = int(getattr(config, "revision", 0)) if config is not None else 0
        self._sync_custom_inputs()
        self._sync_rotation_controls()
        self._render_rot_rows()
        self._loaded_snapshot = self._collect_raw()
        self._refresh_status()
        self.set_interval(0.5, self._poll_live)

    # ------------------------------------------------------------ helpers
    def _live_status_line(self) -> str | None:
        try:
            snap = self.ctx.state.snapshot()
        except Exception:
            return None
        if not (snap.get("playing") or snap.get("paused")):
            return None
        line = snap.get("status_line")
        return str(line) if line else None

    def _sync_custom_inputs(self) -> None:
        for slot in SLOTS:
            try:
                sel = self.query_one(f"#pres-slot-{slot}", Select)
                inp = self.query_one(f"#pres-custom-{slot}", Input)
                inp.display = str(sel.value) == "custom"
            except Exception:
                continue

    def _sync_rotation_controls(self) -> None:
        try:
            rot_on = self.query_one("#pres-rot-enable", Checkbox).value
            sel = self.query_one("#pres-status-display", Select)
            sel.disabled = rot_on
            lbl = self.query_one("#pres-status-display-label", Label)
            lbl.set_class(rot_on, "dimmed")
        except Exception:
            return

    def _render_rot_rows(self) -> None:
        self._rot_rows = self._compute_rot_rows()
        enabled_count = len(self._rot_order)
        live = self._live_status_line()
        self._live_line = live
        for index, value in enumerate(self._rot_rows):
            is_on = value in self._rot_order
            label_text = STATUS_DISPLAY_LABELS.get(value, value)
            if is_on:
                label_text = f"{index + 1}. {label_text}"
            try:
                row = self.query_one(f"#pres-rot-row-{index}")
                row.set_class(not is_on, "off")
                cb = self.query_one(f"#pres-rot-cb-{index}", Checkbox)
                with cb.prevent(Checkbox.Changed):
                    cb.value = is_on
                    cb.label = label_text
                live_text = "SHOWING" if (live == value) else ""
                self.query_one(f"#pres-rot-live-{index}", Static).update(live_text)
                up_btn = self.query_one(f"#pres-rot-up-{index}", Button)
                down_btn = self.query_one(f"#pres-rot-down-{index}", Button)
                up_btn.disabled = (not is_on) or index == 0
                down_btn.disabled = (not is_on) or index >= enabled_count - 1
            except Exception:
                log.debug("could not render rotation row %d", index, exc_info=True)

    def _fill(self, cfg: dict) -> None:
        try:
            for slot in SLOTS:
                sel_val, custom_val = _split_slot_source(cfg.get(slot))
                sel = self.query_one(f"#pres-slot-{slot}", Select)
                with sel.prevent(Select.Changed):
                    sel.value = sel_val
                inp = self.query_one(f"#pres-custom-{slot}", Input)
                with inp.prevent(Input.Changed):
                    inp.value = custom_val
                inp.display = sel_val == "custom"

            display_val = cfg.get("status_display")
            if display_val not in STATUS_DISPLAY_OPTIONS:
                display_val = "state"
            sel_disp = self.query_one("#pres-status-display", Select)
            with sel_disp.prevent(Select.Changed):
                sel_disp.value = display_val

            rot_cb = self.query_one("#pres-rot-enable", Checkbox)
            with rot_cb.prevent(Checkbox.Changed):
                rot_cb.value = bool(cfg.get("status_rotation"))

            self._rot_order = self._clean_rot_order(cfg.get("status_rotation_order"))

            interval = self._clean_interval(cfg.get("status_rotation_interval"))
            sel_int = self.query_one("#pres-rot-interval", Select)
            with sel_int.prevent(Select.Changed):
                sel_int.set_options(_rotation_interval_options(interval))
                sel_int.value = interval

            self._sync_rotation_controls()
            self._render_rot_rows()
            self._loaded_snapshot = self._collect_raw()
        except Exception:
            log.debug("could not fill the presence config form", exc_info=True)

    def _collect_raw(self) -> dict:
        slots: dict[str, tuple[str, str]] = {}
        for slot in SLOTS:
            sel_val = str(self.query_one(f"#pres-slot-{slot}", Select).value)
            custom_val = self.query_one(f"#pres-custom-{slot}", Input).value.strip()
            slots[slot] = (sel_val, custom_val)
        raw_interval = self.query_one("#pres-rot-interval", Select).value
        interval = int(raw_interval) if isinstance(raw_interval, int) else 30
        return {
            "slots": slots,
            "status_display": str(self.query_one("#pres-status-display", Select).value),
            "status_rotation": bool(self.query_one("#pres-rot-enable", Checkbox).value),
            "status_rotation_order": list(self._rot_order),
            "status_rotation_interval": max(
                ROTATION_MIN_INTERVAL, min(ROTATION_MAX_INTERVAL, interval)
            ),
        }

    def _is_dirty(self) -> bool:
        if self._loaded_snapshot is None:
            return False
        try:
            return self._collect_raw() != self._loaded_snapshot
        except Exception:
            return False

    def _build_mapping(self) -> tuple[dict | None, list[str]]:
        raw = self._collect_raw()
        problems: list[str] = []
        mapping: dict = {}
        slot_titles = dict(PRESENCE_SLOT_LABELS)
        for slot in SLOTS:
            sel_val, custom_val = raw["slots"][slot]
            if sel_val == "custom":
                if not custom_val:
                    problems.append(f"{slot_titles[slot]}: custom text cannot be blank")
                    continue
                value = f"{CUSTOM_PREFIX}{custom_val}"
            else:
                value = sel_val
            if not valid_source(value):
                problems.append(f"{slot_titles[slot]}: invalid source")
                continue
            mapping[slot] = value
        display = raw["status_display"]
        if display not in STATUS_DISPLAY_OPTIONS:
            problems.append("invalid member-list line")
        else:
            mapping["status_display"] = display
        mapping["status_rotation"] = bool(raw["status_rotation"])
        mapping["status_rotation_order"] = self._clean_rot_order(
            raw["status_rotation_order"]
        )
        mapping["status_rotation_interval"] = self._clean_interval(
            raw["status_rotation_interval"]
        )
        if problems:
            return None, problems
        return mapping, []

    def _track_meta(self) -> dict:
        try:
            snap = self.ctx.state.snapshot()
        except Exception:
            snap = {}
        if snap.get("title"):
            return {
                "title": snap.get("title") or "",
                "artist": snap.get("artist") or "",
                "album": snap.get("album") or "",
                "album artist": snap.get("artist") or "",
                "genre": "",
            }
        return {
            "title": "Sample Track",
            "artist": "Sample Artist",
            "album": "Sample Album",
            "album artist": "Sample Artist",
            "genre": "Electronic",
        }

    def _refresh_status(self) -> None:
        config = self._config()
        path = str(getattr(config, "path", "")) if config is not None else ""
        try:
            rot_on = self.query_one("#pres-rot-enable", Checkbox).value
            display = str(self.query_one("#pres-status-display", Select).value)
        except Exception:
            return
        if rot_on:
            if self._rot_order:
                mode = f"rotation: {' → '.join(self._rot_order)}"
            else:
                mode = "rotation enabled (no lines checked — falls back to static)"
        else:
            mode = f"member list: {display}"
        sub_parts = [mode]
        if path:
            sub_parts.append(path)
        if self._external_notice:
            sub_parts.append("updated externally — press Reload to sync")
        self.query_one("#presence-sub", Static).update(
            Text("  ·  ".join(sub_parts), style=WARN if self._external_notice else FAINT)
        )

        mapping, problems = self._build_mapping()
        if problems:
            self.query_one("#pres-preview", Static).update(
                Text("  ·  ".join(problems), style=WARN)
            )
            return
        assert mapping is not None
        meta = self._track_meta()
        preview_parts = []
        for idx, slot in enumerate(SLOTS, start=1):
            resolved = slot_value(mapping.get(slot), meta) or "(empty)"
            preview_parts.append(f"L{idx}: {resolved}")
        self.query_one("#pres-preview", Static).update(
            Text("Preview: " + "  |  ".join(preview_parts), style=DIM)
        )

    def _poll_live(self) -> None:
        live = self._live_status_line()
        if live != self._live_line:
            self._render_rot_rows()
        config = self._config()
        if config is None:
            return
        rev = int(getattr(config, "revision", 0))
        if rev != self._seen_rev:
            if not self._is_dirty():
                self._fill(config.get())
                self._seen_rev = rev
                self._external_notice = False
                self._refresh_status()
            elif not self._external_notice:
                self._external_notice = True
                self._refresh_status()

    def _notify_change(self) -> None:
        callback = self.ctx.on_config_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("presence config refresh callback failed")

    # ------------------------------------------------------------ actions
    def action_dismiss_screen(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        config = self._config()
        if config is None:
            return
        mapping, problems = self._build_mapping()
        if problems or mapping is None:
            self.app.notify(
                "could not save: " + "; ".join(problems or ["invalid values"]),
                severity="error",
            )
            self._refresh_status()
            return
        saved = config.set(mapping)
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(saved)
        self._refresh_status()
        self._notify_change()
        self.app.notify("Discord presence settings saved", timeout=3)

    def action_reload(self) -> None:
        config = self._config()
        if config is None:
            return
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(config.get())
        self._refresh_status()
        self.app.notify("reloaded presence settings", timeout=2)

    def _move_rot(self, index: int, delta: int) -> None:
        target = index + delta
        if not (0 <= index < len(self._rot_order) and 0 <= target < len(self._rot_order)):
            return
        self._rot_order[index], self._rot_order[target] = (
            self._rot_order[target],
            self._rot_order[index],
        )
        self._render_rot_rows()
        self._refresh_status()

    def on_select_changed(self, event: Select.Changed) -> None:
        sid = event.select.id or ""
        if sid.startswith("pres-slot-"):
            slot = sid[len("pres-slot-"):]
            self._sync_custom_inputs()
            if str(event.value) == "custom":
                try:
                    inp = self.query_one(f"#pres-custom-{slot}", Input)
                    if not inp.value.strip():
                        inp.focus()
                except Exception:
                    pass
            self._refresh_status()
        elif sid in ("pres-status-display", "pres-rot-interval"):
            self._refresh_status()

    def on_input_changed(self, event: Input.Changed) -> None:
        if (event.input.id or "").startswith("pres-custom-"):
            self._refresh_status()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        cid = event.checkbox.id or ""
        if cid == "pres-rot-enable":
            self._sync_rotation_controls()
            self._refresh_status()
        elif cid.startswith("pres-rot-cb-"):
            try:
                index = int(cid[len("pres-rot-cb-"):])
            except ValueError:
                return
            if not (0 <= index < len(self._rot_rows)):
                return
            val = self._rot_rows[index]
            if event.value:
                if val not in self._rot_order:
                    self._rot_order.append(val)
            else:
                self._rot_order = [v for v in self._rot_order if v != val]
            self._render_rot_rows()
            self._refresh_status()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "pres-save":
            self.action_save()
        elif button_id == "pres-reload":
            self.action_reload()
        elif button_id == "pres-close":
            self.dismiss(None)
        elif button_id.startswith("pres-rot-up-"):
            try:
                self._move_rot(int(button_id[len("pres-rot-up-"):]), -1)
            except ValueError:
                return
        elif button_id.startswith("pres-rot-down-"):
            try:
                self._move_rot(int(button_id[len("pres-rot-down-"):]), 1)
            except ValueError:
                return


class IdlePresenceScreen(ModalScreen[None]):
    """Editor for the easy-to-edit custom presence file (`idle-presence.conf`)."""

    BINDINGS = [
        Binding("escape", "dismiss_screen", "Close", show=False),
        Binding("ctrl+s", "save", "Save", show=False),
    ]

    def __init__(self, ctx: UiContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._seen_rev: int = -1
        self._loaded_snapshot: dict | None = None
        self._external_notice: bool = False

    def _config(self):
        return self.ctx.idle_config

    def _cfg(self) -> dict:
        config = self._config()
        return config.get() if config is not None else {}

    def compose(self) -> ComposeResult:
        cfg = self._cfg()
        with VerticalScroll(id="idle-dialog"):
            yield Label("Custom Discord presence", id="idle-title")
            yield Static("", id="idle-sub")
            with Vertical(classes="card"):
                yield Label("Lines", classes="card-title")
                yield Label("Activity type", classes="field-label")
                yield Select(
                    [
                        ("Listening", "listening"),
                        ("Playing", "playing"),
                        ("Watching", "watching"),
                        ("Competing", "competing"),
                    ],
                    value=cfg.get("activity_type", "listening"),
                    allow_blank=False,
                    id="idle-type",
                )
                for key, label in (
                    ("name", "Line 1 (bold)"),
                    ("details", "Line 2"),
                    ("state", "Line 3"),
                    ("large_text", "Line 4 (image hover text)"),
                ):
                    yield Label(label, classes="field-label")
                    yield Input(value=str(cfg.get(key) or ""), id=f"idle-{key}")
            with Vertical(classes="card"):
                yield Label("Image", classes="card-title")
                yield Label(
                    "https URL, Discord asset key, or local file path",
                    classes="field-label",
                )
                yield Input(value=str(cfg.get("image") or ""), id="idle-image")
                yield Static("", id="idle-image-status")
            with Vertical(classes="card"):
                yield Label("Behavior", classes="card-title")
                yield Checkbox(
                    "Show this presence when stopped, paused, or pre-tunnel",
                    value=bool(cfg.get("enabled")),
                    id="idle-enabled",
                )
                yield Checkbox(
                    "Show an elapsed timer",
                    value=bool(cfg.get("show_timer")),
                    id="idle-timer",
                )
                yield Label("Member list shows", classes="field-label")
                yield Select(
                    [
                        ("First line", "name"),
                        ("Second line", "details"),
                        ("Third line", "state"),
                    ],
                    value=cfg.get("status_display", "name"),
                    allow_blank=False,
                    id="idle-status_display",
                )
            with Horizontal(id="idle-actions"):
                yield Button("Save", id="idle-save", variant="primary")
                yield Button("Reload", id="idle-reload")
                yield Button("Copy path", id="idle-copy")
                yield Button("Close", id="idle-close")

    def on_mount(self) -> None:
        config = self._config()
        self._seen_rev = int(getattr(config, "revision", 0)) if config is not None else 0
        self._loaded_snapshot = self._collect()
        self._refresh_status()
        self.set_interval(0.5, self._poll_external)

    # ------------------------------------------------------------ helpers
    def _fill(self, cfg: dict) -> None:
        try:
            sel_type = self.query_one("#idle-type", Select)
            with sel_type.prevent(Select.Changed):
                sel_type.value = cfg.get("activity_type", "listening")
            for key in ("name", "details", "state", "large_text", "image"):
                inp = self.query_one(f"#idle-{key}", Input)
                with inp.prevent(Input.Changed):
                    inp.value = str(cfg.get(key) or "")
            sel_disp = self.query_one("#idle-status_display", Select)
            with sel_disp.prevent(Select.Changed):
                sel_disp.value = cfg.get("status_display", "name")
            cb_en = self.query_one("#idle-enabled", Checkbox)
            with cb_en.prevent(Checkbox.Changed):
                cb_en.value = bool(cfg.get("enabled"))
            cb_tm = self.query_one("#idle-timer", Checkbox)
            with cb_tm.prevent(Checkbox.Changed):
                cb_tm.value = bool(cfg.get("show_timer"))
            self._loaded_snapshot = self._collect()
        except Exception:
            log.debug("could not fill the custom presence form", exc_info=True)

    def _is_dirty(self) -> bool:
        if self._loaded_snapshot is None:
            return False
        try:
            return self._collect() != self._loaded_snapshot
        except Exception:
            return False

    def _poll_external(self) -> None:
        config = self._config()
        if config is None:
            return
        config.reload_if_changed()
        rev = int(getattr(config, "revision", 0))
        if rev != self._seen_rev:
            if not self._is_dirty():
                self._fill(config.get())
                self._seen_rev = rev
                self._external_notice = False
            else:
                self._external_notice = True
        self._refresh_status()

    def _collect(self) -> dict:
        def text(key: str) -> str:
            return self.query_one(f"#idle-{key}", Input).value

        return {
            "enabled": self.query_one("#idle-enabled", Checkbox).value,
            "activity_type": str(self.query_one("#idle-type", Select).value),
            "name": text("name"),
            "details": text("details"),
            "state": text("state"),
            "large_text": text("large_text"),
            "image": text("image"),
            "status_display": str(self.query_one("#idle-status_display", Select).value),
            "show_timer": self.query_one("#idle-timer", Checkbox).value,
        }

    def _refresh_status(self) -> None:
        config = self._config()
        if config is None:
            return
        cfg = config.get()
        kind, path = idle_image_target(cfg.get("image"), config.path.parent)
        if kind == "none":
            status = "no image — Discord shows the text lines only"
        elif kind == "url":
            status = "image URL — works immediately"
        elif kind == "asset":
            status = "Discord asset key — works immediately"
        elif path is not None and local_idle_image_ok(path):
            status = "local image — served via the tunnel once it is ready"
        else:
            status = f"local image missing or unsupported: {path}"
        tunnel = self.ctx.tunnel
        ready = bool(tunnel is not None and tunnel.ready)
        detail = "tunnel ready" if ready else "tunnel not ready yet"
        sub = f"{config.path}  ·  {detail}"
        if self._external_notice:
            sub += "  ·  updated externally — press Reload to sync"
        self.query_one("#idle-sub", Static).update(
            Text(sub, style=WARN if self._external_notice else FAINT)
        )
        self.query_one("#idle-image-status", Static).update(Text(status, style=DIM))

    def _notify_change(self) -> None:
        callback = self.ctx.on_idle_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("custom presence refresh callback failed")

    # ------------------------------------------------------------ actions
    def action_dismiss_screen(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        config = self._config()
        if config is None:
            return
        try:
            config.set(self._collect())
        except ValueError:
            self.app.notify("could not save: invalid values", severity="error")
            return
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(config.get())
        self._refresh_status()
        self._notify_change()
        self.app.notify("custom presence saved", timeout=3)

    def action_reload(self) -> None:
        config = self._config()
        if config is None:
            return
        config.reload_if_changed()
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(config.get())
        self._refresh_status()
        self.app.notify("reloaded from file", timeout=2)

    def action_copy_path(self) -> None:
        config = self._config()
        if config is None:
            return
        text = str(config.path)
        try:
            self.app.copy_to_clipboard(text)
        except Exception:
            log.debug("OSC52 copy failed", exc_info=True)
        threading.Thread(
            target=copy_to_system_clipboard, args=(text,), daemon=True, name="clipboard"
        ).start()
        self.app.notify(f"copied {text}", timeout=3)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "idle-save":
            self.action_save()
        elif button_id == "idle-reload":
            self.action_reload()
        elif button_id == "idle-copy":
            self.action_copy_path()
        elif button_id == "idle-close":
            self.dismiss(None)


class CustomButtonsScreen(ModalScreen[None]):
    """Editor for the up-to-two custom Discord Rich Presence buttons.

    Discord shows at most two buttons; each needs a 1-32 character label and
    an http(s) URL. Labels and URLs may embed track placeholders, which are
    filled from the current track and skipped on the idle presence.
    """

    BINDINGS = [
        Binding("escape", "dismiss_screen", "Close", show=False),
        Binding("ctrl+s", "save", "Save", show=False),
    ]

    def __init__(self, ctx: UiContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._seen_rev: int = -1
        self._loaded_snapshot: dict | None = None
        self._external_notice: bool = False

    def _config(self):
        return self.ctx.config

    def _cfg(self) -> dict:
        config = self._config()
        if config is None:
            return normalize_buttons_config({})
        try:
            return config.get()
        except Exception:
            return normalize_buttons_config({})

    def compose(self) -> ComposeResult:
        cfg = self._cfg()
        slots = [dict(slot) for slot in (cfg.get("buttons") or [])]
        while len(slots) < BUTTON_MAX_COUNT:
            slots.append(dict(DEFAULT_BUTTON))
        with VerticalScroll(id="buttons-dialog"):
            yield Label("Custom Discord buttons", id="buttons-title")
            yield Static("", id="buttons-sub")
            with Vertical(classes="card"):
                yield Label("Show buttons", classes="card-title")
                yield Checkbox(
                    "Enable custom buttons",
                    value=bool(cfg.get("buttons_enabled")),
                    id="buttons-enabled",
                )
                yield Checkbox(
                    "On the active music presence",
                    value=bool(cfg.get("buttons_on_music")),
                    id="buttons-on-music",
                )
                yield Checkbox(
                    "On the custom idle / paused presence",
                    value=bool(cfg.get("buttons_on_idle")),
                    id="buttons-on-idle",
                )
                yield Label(
                    "Placeholders: {title} {artist} {album} {album_artist} {genre} "
                    "— URL-encoded inside links; buttons that need a track stay hidden "
                    "on the idle presence",
                    classes="field-label",
                )
            for index in range(BUTTON_MAX_COUNT):
                slot = slots[index]
                with Vertical(classes="card"):
                    yield Label(f"Button {index + 1}", classes="card-title")
                    yield Checkbox(
                        "Enabled",
                        value=bool(slot.get("enabled")),
                        id=f"buttons-b{index}-enabled",
                    )
                    yield Label("Label (1–32 characters)", classes="field-label")
                    yield Input(
                        value=str(slot.get("label") or ""),
                        max_length=BUTTON_LABEL_LIMIT,
                        id=f"buttons-b{index}-label",
                    )
                    yield Label("URL (http:// or https://)", classes="field-label")
                    yield Input(
                        value=str(slot.get("url") or ""),
                        max_length=BUTTON_URL_LIMIT,
                        id=f"buttons-b{index}-url",
                    )
                    yield Static("", classes="button-status", id=f"buttons-b{index}-status")
            with Horizontal(id="buttons-actions"):
                yield Button("Save", id="buttons-save", variant="primary")
                yield Button("Reload", id="buttons-reload")
                yield Button("Close", id="buttons-close")

    def on_mount(self) -> None:
        config = self._config()
        self._seen_rev = int(getattr(config, "revision", 0)) if config is not None else 0
        self._loaded_snapshot = self._collect()
        self._refresh_status()
        self.set_interval(0.5, self._poll_external)

    # ------------------------------------------------------------ helpers
    def _fill(self, cfg: dict) -> None:
        try:
            cb_en = self.query_one("#buttons-enabled", Checkbox)
            with cb_en.prevent(Checkbox.Changed):
                cb_en.value = bool(cfg.get("buttons_enabled"))
            cb_m = self.query_one("#buttons-on-music", Checkbox)
            with cb_m.prevent(Checkbox.Changed):
                cb_m.value = bool(cfg.get("buttons_on_music"))
            cb_i = self.query_one("#buttons-on-idle", Checkbox)
            with cb_i.prevent(Checkbox.Changed):
                cb_i.value = bool(cfg.get("buttons_on_idle"))
            slots = list(cfg.get("buttons") or [])
            for index in range(BUTTON_MAX_COUNT):
                slot = slots[index] if index < len(slots) else dict(DEFAULT_BUTTON)
                cb = self.query_one(f"#buttons-b{index}-enabled", Checkbox)
                with cb.prevent(Checkbox.Changed):
                    cb.value = bool(slot.get("enabled"))
                lbl = self.query_one(f"#buttons-b{index}-label", Input)
                with lbl.prevent(Input.Changed):
                    lbl.value = str(slot.get("label") or "")
                url = self.query_one(f"#buttons-b{index}-url", Input)
                with url.prevent(Input.Changed):
                    url.value = str(slot.get("url") or "")
            self._loaded_snapshot = self._collect()
        except Exception:
            log.debug("could not fill the custom buttons form", exc_info=True)

    def _is_dirty(self) -> bool:
        if self._loaded_snapshot is None:
            return False
        try:
            return self._collect() != self._loaded_snapshot
        except Exception:
            return False

    def _poll_external(self) -> None:
        config = self._config()
        if config is None:
            return
        rev = int(getattr(config, "revision", 0))
        if rev != self._seen_rev:
            if not self._is_dirty():
                self._fill(config.get())
                self._seen_rev = rev
                self._external_notice = False
                self._refresh_status()
            elif not self._external_notice:
                self._external_notice = True
                self._refresh_status()

    def _slot_from_widgets(self, index: int) -> dict:
        return {
            "enabled": self.query_one(f"#buttons-b{index}-enabled", Checkbox).value,
            "label": self.query_one(f"#buttons-b{index}-label", Input).value,
            "url": self.query_one(f"#buttons-b{index}-url", Input).value,
        }

    def _collect(self) -> dict:
        return {
            "buttons_enabled": self.query_one("#buttons-enabled", Checkbox).value,
            "buttons_on_music": self.query_one("#buttons-on-music", Checkbox).value,
            "buttons_on_idle": self.query_one("#buttons-on-idle", Checkbox).value,
            "buttons": [
                self._slot_from_widgets(index) for index in range(BUTTON_MAX_COUNT)
            ],
        }

    def _track_meta(self) -> dict | None:
        try:
            snap = self.ctx.state.snapshot()
        except Exception:
            return None
        if not snap.get("title"):
            return None
        return {
            "title": snap.get("title"),
            "artist": snap.get("artist") or "",
            "album": snap.get("album") or "",
        }

    def _refresh_status(self) -> None:
        config = self._config()
        path = str(getattr(config, "path", "")) if config is not None else ""
        try:
            enabled = self.query_one("#buttons-enabled", Checkbox).value
            on_music = self.query_one("#buttons-on-music", Checkbox).value
            on_idle = self.query_one("#buttons-on-idle", Checkbox).value
        except Exception:
            return
        scopes = []
        if on_music:
            scopes.append("music")
        if on_idle:
            scopes.append("idle")
        scope_text = " + ".join(scopes) if scopes else "no scope selected"
        state_text = "enabled" if enabled else "disabled"
        sub = f"{state_text} · {scope_text}  ·  {path}"
        if self._external_notice:
            sub += "  ·  updated externally — press Reload to sync"
        self.query_one("#buttons-sub", Static).update(
            Text(sub, style=WARN if self._external_notice else FAINT)
        )

        meta = self._track_meta()
        for index in range(BUTTON_MAX_COUNT):
            slot = self._slot_from_widgets(index)
            try:
                if meta is None:
                    # no track: show what the idle presence would send
                    button, reason = resolve_button(slot, None, for_idle=True)
                else:
                    button, reason = resolve_button(slot, meta)
            except Exception:
                button, reason = None, "invalid"
            if not slot.get("enabled"):
                text, style = "off", FAINT
            elif reason == "ok" and button is not None:
                text = f"will show: {button['label']} → {_short_url(button['url'], 52)}"
                style = OK if (on_music or on_idle) else WARN
            elif reason == "needs a track":
                text, style = "hidden while idle — needs a track", WARN
            else:
                text = {
                    "missing label": "missing label",
                    "missing URL": "missing URL",
                    "URL must be http(s)": "URL must start with http:// or https://",
                }.get(reason, reason)
                style = WARN
            try:
                self.query_one(f"#buttons-b{index}-status", Static).update(
                    Text(text, style=style)
                )
            except Exception:
                return

    def _notify_change(self) -> None:
        callback = self.ctx.on_buttons_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("custom buttons refresh callback failed")

    # ------------------------------------------------------------ actions
    def action_dismiss_screen(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        config = self._config()
        if config is None:
            return
        try:
            config.set_buttons(self._collect())
        except ValueError:
            self.app.notify("could not save: invalid button values", severity="error")
            return
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(config.get())
        self._refresh_status()
        self._notify_change()
        self.app.notify("custom buttons saved", timeout=3)

    def action_reload(self) -> None:
        config = self._config()
        if config is None:
            return
        self._seen_rev = int(getattr(config, "revision", 0))
        self._external_notice = False
        self._fill(config.get())
        self._refresh_status()
        self.app.notify("reloaded custom buttons", timeout=2)

    def on_input_changed(self, event) -> None:  # noqa: ANN001 - textual event
        if (event.input.id or "").startswith("buttons-b"):
            self._refresh_status()

    def on_checkbox_changed(self, event) -> None:  # noqa: ANN001 - textual event
        if (event.checkbox.id or "").startswith("buttons-"):
            self._refresh_status()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "buttons-save":
            self.action_save()
        elif button_id == "buttons-reload":
            self.action_reload()
        elif button_id == "buttons-close":
            self.dismiss(None)


class CoverArtCacheScreen(ModalScreen[None]):
    """Hidden submenu: the whole cover-art cache and tunnel diagnostics."""

    BINDINGS = [
        Binding("escape", "dismiss_screen", "Close", show=False),
        Binding("c", "dismiss_screen", "Close", show=False),
        Binding("y", "copy_row", "Copy URL", show=False),
        Binding("u", "copy_tunnel", "Copy tunnel URL", show=False),
    ]

    def __init__(self, ctx: UiContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._sig: tuple | None = None
        self._rows: list[dict] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="cache-dialog"):
            yield Label("Cover-art cache", id="cache-title")
            yield Static("", id="cache-sub")
            with Vertical(classes="card"):
                yield Label("Local cover file", classes="card-title")
                yield KeyValuePanel(id="cache-file")
            with Vertical(classes="card"):
                yield Label("Tunnel & search sources", classes="card-title")
                yield KeyValuePanel(id="cache-tunnel")
            with Vertical(classes="card", id="cache-table-card"):
                yield Label("Cached tracks (newest first)", classes="card-title")
                yield DataTable(id="cache-table", cursor_type="row", zebra_stripes=True)
            with Horizontal(id="cache-actions"):
                yield Button("Copy tunnel URL", id="cache-copy-url")
                yield Button("Copy selected", id="cache-copy-row")
                yield Button("Close", id="cache-close", variant="primary")

    def on_mount(self) -> None:
        table = self.query_one("#cache-table", DataTable)
        table.add_columns("Track", "Artist", "Source", "Age", "TTL left", "Valid")
        self._refresh()
        self.set_interval(1.0, self._refresh)

    def _refresh(self) -> None:
        artwork = self.ctx.artwork
        tunnel = self.ctx.tunnel.snapshot()
        rows = artwork.cache_entries()
        last_failure = getattr(artwork, "last_failure_kind", None)
        cover = Path(self.ctx.cover_path)
        local_art = self.ctx.local_art
        info = local_art.cover_info() if local_art is not None else cover_info(cover)
        source_label = "in-memory" if info.get("source") == "memory" else str(cover)
        self._rows = rows
        signature = (
            tuple((row["title"], row["artist"], row["source"], int(row["age"]), row["current"]) for row in rows),
            tunnel["status"],
            tunnel["url"],
            tunnel["generation"],
            last_failure,
            info["exists"],
            info["size"],
            info["valid"],
            int(info["age"]),
        )
        if signature == self._sig:
            return
        self._sig = signature

        self.query_one("#cache-sub", Static).update(
            Text(
                "Served to Discord only while the tunnel is ready; nothing is ever uploaded.",
                style=FAINT,
            )
        )

        if not info["exists"] or info["empty"]:
            file_state = "missing"
            format_text, format_style = "no file", f"dim {FAINT}"
        else:
            file_state = f"{info['size']} bytes, changed {fmt_ago(info['age'])}"
            if info["valid"]:
                format_text, format_style = "valid JPEG", OK
            else:
                format_text, format_style = "placeholder / wrong format", WARN

        self.query_one("#cache-file", KeyValuePanel).set_rows(
            [
                ("path", source_label, None),
                ("state", file_state, None),
                ("format", format_text, format_style),
            ]
        )

        if not tunnel["enabled"]:
            tun_text, tun_style = "disabled (--no-tunnel)", f"dim {FAINT}"
        elif tunnel["url"]:
            tun_text, tun_style = f"{tunnel['status']} · {tunnel['url']}", OK
        else:
            tun_text, tun_style = tunnel["status"], WARN
        sources = []
        if getattr(artwork, "itunes", False):
            sources.append("iTunes")
        if getattr(artwork, "deezer", None) is not None:
            sources.append("Deezer")
        self.query_one("#cache-tunnel", KeyValuePanel).set_rows(
            [
                ("tunnel", tun_text, tun_style),
                ("generation", str(tunnel["generation"]), None),
                ("local source", "enabled" if tunnel["enabled"] else "disabled",
                 OK if tunnel["enabled"] else f"dim {FAINT}"),
                ("search sources", ", ".join(sources) if sources else "none", DIM if sources else f"dim {FAINT}"),
                ("last miss", last_failure or "none", WARN if last_failure else f"dim {FAINT}"),
                ("cache size", f"{len(rows)} track(s), TTL {ART_TTL // 60} min", None),
            ]
        )

        table = self.query_one("#cache-table", DataTable)
        previous = table.cursor_row if table.row_count else 0
        table.clear()
        for row in rows:
            table.add_row(
                row["title"][:32],
                row["artist"][:24],
                row["source"],
                fmt_ago(row["age"]),
                fmt_time(row["ttl_left"]),
                "yes" if row["current"] else "stale",
                key=f"{row['title']}|{row['artist']}",
            )
        if rows and previous:
            # keep the selection on the same row across the once-a-second rebuild
            table.move_cursor(row=min(previous, len(rows) - 1))

    # ------------------------------------------------------------- actions
    def action_dismiss_screen(self) -> None:
        self.dismiss(None)

    def _selected_url(self) -> str | None:
        if not self._rows:
            return None
        table = self.query_one("#cache-table", DataTable)
        try:
            index = max(0, table.cursor_row)
        except Exception:
            index = 0
        if index >= len(self._rows):
            return None
        return self._rows[index]["url"]

    def action_copy_row(self) -> None:
        url = self._selected_url()
        if not url:
            self.app.notify("no cache entry to copy", severity="warning", timeout=2)
            return
        self._copy(url)

    def action_copy_tunnel(self) -> None:
        url = self.ctx.tunnel.snapshot().get("url")
        if not url:
            self.app.notify("tunnel is not ready", severity="warning", timeout=2)
            return
        self._copy(f"{url}/art")

    def _copy(self, text: str) -> None:
        try:
            self.app.copy_to_clipboard(text)
        except Exception:
            log.debug("OSC52 copy failed", exc_info=True)
        threading.Thread(
            target=copy_to_system_clipboard, args=(text,), daemon=True, name="clipboard"
        ).start()
        self.app.notify(f"copied {text[:48]}", timeout=3)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "cache-close":
            self.dismiss(None)
        elif button_id == "cache-copy-url":
            self.action_copy_tunnel()
        elif button_id == "cache-copy-row":
            self.action_copy_row()


def _textual_version() -> str:
    try:
        import textual

        return getattr(textual, "__version__", "?")
    except Exception:  # pragma: no cover - defensive
        return "?"


def run(ctx: UiContext) -> None:
    """Compatibility entry point: run the app (blocking)."""
    AirPlayPresenceApp(ctx).run()
