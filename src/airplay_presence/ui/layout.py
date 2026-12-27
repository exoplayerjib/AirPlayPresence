"""Responsive layout rules for the terminal UI, free of any widget code."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..constants import TUI_COMPACT_WIDTH

DISCORD_ROWS = 9
SESSION_ROWS = 9
PATH_ROWS = 3  # file locations: shown only when there is height to spare
CARD_FRAME = 2

HERO_MIN = 12  # frame, titles, progress and a 5-row visualizer
HERO_PLAIN = 9  # without the visualizer
HERO_VISUALIZER_MIN = 10
SIDE_MIN_WIDTH = 116
SIDE_CARDS_MIN = 48
SIDE_CARDS_MAX = 68


@dataclass(frozen=True)
class LayoutPlan:
    """Where the detail cards go and how tall the player is."""

    arrangement: str  # row | stack | side | hidden
    hero_height: int
    cards_height: int
    cards_width: int  # only meaningful for "side"
    paths: bool
    visualizer: bool


def plan_layout(
    width: int,
    height: int,
    *,
    details: bool | None = None,
    visualizer: bool = True,
) -> LayoutPlan:
    """Fit the player and the detail cards into a `width` x `height` pane.

    The visualizer absorbs spare height. The cards give way first: they drop the
    file paths, then move beside the player on wide terminals, then hide.
    `details` is the user's explicit choice; None lets the space decide.
    """
    height = max(1, height)
    hero_min = HERO_MIN if visualizer else HERO_PLAIN
    row = width >= TUI_COMPACT_WIDTH

    def build(arrangement: str, hero: int, cards: int = 0, side: int = 0, paths: bool = False):
        shown = visualizer and hero >= HERO_VISUALIZER_MIN
        return LayoutPlan(arrangement, hero, cards, side, paths, shown)

    def cards_height(paths: bool, stacked: bool) -> int:
        session = SESSION_ROWS + (PATH_ROWS if paths else 0)
        if stacked:
            return DISCORD_ROWS + session + 2 * CARD_FRAME
        return max(DISCORD_ROWS, session) + CARD_FRAME

    if details is False:
        return build("hidden", height)

    below = "row" if row else "stack"
    for paths in (True, False):
        cards = cards_height(paths, stacked=not row)
        if height - cards >= hero_min:
            hero = height - cards if visualizer else HERO_PLAIN
            return build(below, hero, cards, paths=paths)
    if width >= SIDE_MIN_WIDTH:
        side = min(SIDE_CARDS_MAX, max(SIDE_CARDS_MIN, width * 2 // 5))
        paths = height >= cards_height(True, stacked=True)
        return build("side", height, height, side, paths)
    if details:  # asked for without room: the pane scrolls
        return build(below, min(height, hero_min), cards_height(False, stacked=not row))
    return build("hidden", height)


@dataclass(frozen=True)
class Action:
    """One footer entry; higher `keep` survives longer on narrow terminals."""

    id: str
    key: str
    label: str
    short: str
    keep: int


def fit_actions(actions: Sequence[Action], width: int, chrome: int = 3) -> dict[str, str]:
    """`{id: label}` for the entries that fit, `chrome` cells around each label."""

    def used(items: Sequence[tuple[Action, str]]) -> int:
        return sum(len(a.key) + 1 + len(text) + chrome for a, text in items)

    full = [(action, action.label) for action in actions]
    if used(full) <= width:
        return {action.id: text for action, text in full}
    items = [(action, action.short) for action in actions]
    while len(items) > 1 and used(items) > width:
        items.remove(min(items, key=lambda item: item[0].keep))
    return {action.id: text for action, text in items}
