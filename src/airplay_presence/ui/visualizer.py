"""Cava-style audio visualizer: spectrum smoothing and the Textual widget.

The receiver only reports raw band magnitudes for the audio that is sounding
right now. Everything that makes the bars look good (automatic sensitivity,
gravity, easing) lives here, so each attached terminal animates independently
at its own size and frame rate.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Callable, Sequence

from rich.color import Color
from rich.segment import Segment
from rich.style import Style

from textual.geometry import Region
from textual.strip import Strip
from textual.widget import Widget

from ..constants import SPECTRUM_FPS
from .theme import CARD_BG, LINE, SPECTRUM_STOPS

log = logging.getLogger("airplay-presence")

# bands -> (left, right) magnitudes ordered low to high, None while nothing sounds
SpectrumSource = Callable[[int], "tuple[Sequence[float], Sequence[float]] | None"]

BLOCKS = " ▁▂▃▄▅▆▇█"
BASELINE = "▁"
# below this the input is digital silence: do not wind the sensitivity up on it
SILENCE = 1e-5
SETTLED = 0.004


class SpectrumSmoother:
    """Turn raw magnitudes into 0..1 bar heights that move like cava's.

    * auto sensitivity: backs off quickly when bars would clip, creeps back up
      while there is headroom, so quiet and loud tracks both fill the pane;
    * gravity: a bar rises at once but falls with constant acceleration;
    * easing: two short low-passes in a row, which hide the frame-to-frame FFT
      flutter and let a bar speed up and slow down instead of jerking.

    All rates are per second, so the motion does not depend on the frame rate.
    """

    GRAVITY = 3.2
    EASE = 0.025  # seconds, each of the two stages
    BACKOFF = 1.6
    RECOVER = 0.10
    # the first notes after silence should find their level within a few frames
    WARMUP = 20.0

    def __init__(self) -> None:
        self._sensitivity = 1.0
        self._warming = True
        self._peak: list[float] = []
        self._fall: list[float] = []
        self._mid: list[float] = []
        self._out: list[float] = []

    @property
    def settled(self) -> bool:
        return all(value < SETTLED for value in self._out)

    def reset(self) -> None:
        self._out = [0.0] * len(self._out)
        self._peak = list(self._out)
        self._fall = list(self._out)
        self._mid = list(self._out)

    def step(self, raw: Sequence[float], dt: float) -> list[float]:
        count = len(raw)
        if count != len(self._out):  # first frame, or the terminal was resized
            self._peak = [0.0] * count
            self._fall = [0.0] * count
            self._mid = [0.0] * count
            self._out = [0.0] * count
        dt = min(max(dt, 0.0), 0.25)
        loudest = max(raw, default=0.0)
        if loudest > SILENCE:
            if loudest * self._sensitivity > 1.0:
                if self._warming:
                    self._sensitivity = 1.0 / loudest
                    self._warming = False
                else:
                    self._sensitivity *= math.exp(-self.BACKOFF * dt)
            else:
                rate = self.WARMUP if self._warming else self.RECOVER
                self._sensitivity *= math.exp(rate * dt)
        ease = 1.0 - math.exp(-dt / self.EASE)
        for index, value in enumerate(raw):
            target = min(1.0, value * self._sensitivity)
            fall = self._fall[index] + dt
            falling = self._peak[index] - self.GRAVITY * fall * fall
            if target >= falling:
                self._peak[index] = falling = target
                fall = 0.0
            self._fall[index] = fall
            self._mid[index] += (falling - self._mid[index]) * ease
            self._out[index] += (self._mid[index] - self._out[index]) * ease
        return self._out


def bar_geometry(width: int) -> tuple[int, int, int]:
    """`(bars, bar_width, gap)` for a pane: an even bar count that fits `width`."""
    if width < 48:
        bar, gap = 1, 1
    elif width < 180:
        bar, gap = 2, 1
    else:
        bar, gap = 3, 1
    bars = (width + gap) // (bar + gap)
    return max(2, bars - bars % 2), bar, gap


def gradient(height: int, stops: Sequence[str] = SPECTRUM_STOPS) -> list[Style]:
    """One style per row, bottom row first."""
    colors = [Color.parse(stop).get_truecolor() for stop in stops]
    background = Color.parse(CARD_BG)
    styles = []
    for row in range(height):
        at = (row / (height - 1) if height > 1 else 0.0) * (len(colors) - 1)
        index = min(int(at), len(colors) - 2)
        low, high, mix = colors[index], colors[index + 1], at - index
        channels = (round(a + (b - a) * mix) for a, b in zip(low, high))
        styles.append(Style(color=Color.from_rgb(*channels), bgcolor=background))
    return styles


class SpectrumView(Widget):
    """Stereo spectrum: bass meets in the middle, treble at the outer edges."""

    DEFAULT_CSS = """
    SpectrumView {
        width: 100%;
        height: 1fr;
    }
    """

    def __init__(self, source: "SpectrumSource | None", **kwargs) -> None:
        super().__init__(**kwargs)
        self.source = source
        self.smoother = SpectrumSmoother()
        self._rows: list[str] = []
        self._styles: list[Style] = []
        self._idle_style = Style(color=LINE, bgcolor=CARD_BG)
        self._last = 0.0
        self._timer = None
        self._active = False

    @property
    def animating(self) -> bool:
        return self._timer is not None

    def set_active(self, active: bool) -> None:
        """Start on playback; stopping happens by itself once the bars land."""
        if active and self._timer is None and self.source is not None:
            self._last = time.monotonic()
            self._timer = self.set_interval(1.0 / SPECTRUM_FPS, self._frame)
            self.refresh()
        self._active = active

    def _stop(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
            self.refresh()

    def _frame(self) -> None:
        width, height = self.size
        # hidden (fullscreen logs) or covered by a dialog: do not burn CPU
        if width < 2 or height < 1 or self.app.screen is not self.screen:
            self._last = time.monotonic()
            return
        now = time.monotonic()
        dt, self._last = now - self._last, now
        bars, _bar, _gap = bar_geometry(width)
        half = bars // 2
        levels = None
        if self._active:
            try:
                levels = self.source(half)
            except Exception:
                log.exception("visualizer source failed; animation stopped")
                self.source = None
                self._active = False
        if levels is not None and len(levels[0]) == half and len(levels[1]) == half:
            raw = [*reversed(levels[0]), *levels[1]]
        else:
            raw = [0.0] * bars
        heights = self.smoother.step(raw, dt)
        if not self._active and self.smoother.settled:
            self.smoother.reset()
            self._stop()
        self._paint(heights, width, height)

    def _paint(self, heights: Sequence[float], width: int, height: int) -> None:
        bars, bar, gap = bar_geometry(width)
        margin = " " * ((width - (bars * (bar + gap) - gap)) // 2)
        spacer = " " * gap
        top = height * 8
        eighths = [max(1, min(top, round(value * top))) for value in heights]
        # glyphs[top + n] is a cell whose bar reaches n eighths above its floor:
        # a lookup, because this runs for every cell of every frame
        glyphs = [BLOCKS[0] * bar] * top + [block * bar for block in BLOCKS]
        glyphs += [BLOCKS[-1] * bar] * (top - 8)
        rows = []
        for base in range(top, 0, -8):  # bottom row first
            cells = spacer.join([glyphs[base + level] for level in eighths])
            rows.append((margin + cells).ljust(width))
        if len(rows) != len(self._rows):
            self._rows = rows
            self._styles = gradient(height)
            self.refresh()
            return
        dirty = [
            Region(0, height - 1 - index, width, 1)
            for index, (old, new) in enumerate(zip(self._rows, rows))
            if old != new
        ]
        self._rows = rows
        if dirty:
            self.refresh(*dirty)

    def on_resize(self, event) -> None:  # noqa: ANN001 - textual event
        self._rows = []
        self.refresh()

    def render_line(self, y: int) -> Strip:
        width, height = self.size
        row = height - 1 - y
        if len(self._rows) == height and 0 <= row < height:
            idle = row == 0 and self._timer is None
            style = self._idle_style if idle else self._styles[row]
            return Strip([Segment(self._rows[row], style)], width)
        bars, bar, gap = bar_geometry(width)
        text = ""
        if row == 0:
            line = (" " * gap).join([BASELINE * bar] * bars)
            text = " " * ((width - len(line)) // 2) + line
        return Strip([Segment(text.ljust(width), self._idle_style)], width)
