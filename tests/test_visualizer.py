from __future__ import annotations

import pytest

from airplay_presence.constants import SPECTRUM_FPS
from airplay_presence.ui.layout import (
    HERO_MIN,
    HERO_VISUALIZER_MIN,
    Action,
    fit_actions,
    plan_layout,
)
from airplay_presence.ui.tui import AirPlayPresenceApp, HelpScreen
from airplay_presence.ui.visualizer import SpectrumSmoother, SpectrumView, bar_geometry, gradient
from tests.test_tui import _make_ctx

FRAME = 1.0 / SPECTRUM_FPS


def _loud(bands: int):
    return [0.05] * bands, [0.05] * bands


# ---------------------------------------------------------------- smoothing
@pytest.mark.parametrize("loudness", [0.0005, 0.05, 5.0])
def test_smoother_fills_the_pane_at_any_volume(loudness):
    smoother = SpectrumSmoother()
    for _ in range(SPECTRUM_FPS * 2):
        out = smoother.step([loudness, loudness / 2], FRAME)
    assert 0.8 < out[0] <= 1.0
    assert out[1] == pytest.approx(out[0] / 2, abs=0.1)


def test_smoother_rises_fast_falls_with_gravity_and_settles():
    smoother = SpectrumSmoother()
    for _ in range(SPECTRUM_FPS * 2):
        smoother.step([1.0], FRAME)
    heights = []
    for _ in range(3):  # a thirtieth of a second each; the first overcomes momentum
        for _ in range(SPECTRUM_FPS // 30):
            out = smoother.step([0.0], FRAME)
        heights.append(out[0])
    first, second = heights[0] - heights[1], heights[1] - heights[2]
    assert 0 < first < second  # accelerating, not snapping to zero
    for _ in range(SPECTRUM_FPS):
        smoother.step([0.0], FRAME)
    assert smoother.settled
    # and back up within a tenth of a second
    for _ in range(SPECTRUM_FPS // 10):
        out = smoother.step([1.0], FRAME)
    assert out[0] > 0.8


def test_smoother_eases_into_a_jump_instead_of_jerking():
    smoother = SpectrumSmoother()
    for _ in range(SPECTRUM_FPS):
        smoother.step([1.0, 0.0], FRAME)
    heights = [0.0]
    for _ in range(SPECTRUM_FPS // 5):
        heights.append(smoother.step([1.0, 1.0], FRAME)[1])
    moves = [b - a for a, b in zip(heights, heights[1:])]
    fastest = moves.index(max(moves))
    assert fastest > 0
    assert moves[: fastest + 1] == sorted(moves[: fastest + 1])
    assert moves[fastest:] == sorted(moves[fastest:], reverse=True)
    assert max(moves) < 0.15


def test_repaints_keep_up_with_the_animation():
    from textual.screen import UPDATE_PERIOD

    assert UPDATE_PERIOD <= FRAME


@pytest.mark.parametrize("height", [1, 2, 9])
def test_bars_are_drawn_in_eighths_of_a_row(height, monkeypatch):
    view = SpectrumView(None)
    monkeypatch.setattr(view, "refresh", lambda *_args, **_kwargs: view)
    levels = [0.0, 0.3, 0.5, 1.0]
    view._paint(levels, 7, height)  # four bars, one cell each, one cell apart
    assert len(view._rows) == height and all(len(row) == 7 for row in view._rows)
    for index, level in enumerate(levels):
        column = [row[index * 2] for row in view._rows]
        drawn = sum(" ▁▂▃▄▅▆▇█".index(cell) for cell in column)
        assert drawn == max(1, round(level * height * 8))  # never below the baseline
        assert column == sorted(column, key=" ▁▂▃▄▅▆▇█".index, reverse=True)


def test_smoother_ignores_silence_and_follows_a_resize():
    smoother = SpectrumSmoother()
    for _ in range(SPECTRUM_FPS * 5):
        smoother.step([0.0] * 4, FRAME)
    assert smoother._sensitivity == 1.0  # silence must not wind the gain up
    assert len(smoother.step([0.5] * 10, FRAME)) == 10


def test_smoother_motion_does_not_depend_on_the_frame_rate():
    results = []
    for fps in (15, 60):
        smoother = SpectrumSmoother()
        for _ in range(fps):
            smoother.step([1.0], 1 / fps)
        for _ in range(fps // 5):
            out = smoother.step([0.0], 1 / fps)
        results.append(out[0])
    assert results[0] == pytest.approx(results[1], abs=0.12)


@pytest.mark.parametrize("width", [2, 3, 10, 47, 48, 74, 114, 179, 180, 400])
def test_bars_fit_the_width_and_split_evenly(width):
    bars, bar, gap = bar_geometry(width)
    assert bars % 2 == 0
    assert bars * (bar + gap) - gap <= max(width, 3)
    assert len(gradient(1)) == 1


# ------------------------------------------------------------------- layout
def test_layout_never_overflows_unless_details_are_forced():
    for width in range(30, 260, 7):
        for height in range(5, 80):
            for visualizer in (True, False):
                plan = plan_layout(width, height, visualizer=visualizer)
                if plan.arrangement in ("row", "stack"):
                    assert plan.hero_height + plan.cards_height <= height
                else:
                    assert plan.hero_height == height
                if plan.visualizer:
                    assert visualizer and plan.hero_height >= HERO_VISUALIZER_MIN


def test_layout_adapts_to_the_shape_of_the_terminal():
    assert plan_layout(200, 48).arrangement == "row"
    assert plan_layout(200, 48).paths is True
    assert plan_layout(160, 22).arrangement == "side"
    assert plan_layout(80, 22).arrangement == "hidden"
    assert plan_layout(90, 46).arrangement == "stack"
    # extra height goes to the visualizer
    assert plan_layout(120, 60).hero_height - plan_layout(120, 50).hero_height == 10
    # the user's choice wins in both directions
    assert plan_layout(200, 48, details=False).arrangement == "hidden"
    forced = plan_layout(80, 22, details=True)
    assert forced.arrangement == "stack" and forced.hero_height == HERO_MIN


def test_footer_drops_the_least_important_entries_first():
    actions = [
        Action("a", "A", "A long label", "Short", 1),
        Action("b", "B", "Another label", "Other", 3),
        Action("c", "C", "Third", "Third", 2),
    ]
    assert fit_actions(actions, 200) == {"a": "A long label", "b": "Another label", "c": "Third"}
    assert fit_actions(actions, 32) == {"a": "Short", "b": "Other", "c": "Third"}
    assert fit_actions(actions, 22) == {"b": "Other", "c": "Third"}
    assert fit_actions(actions, 1) == {"b": "Other"}


# ---------------------------------------------------------------------- app
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(200, 50), (120, 36), (160, 24), (80, 24), (60, 20), (40, 12)])
async def test_tui_shows_everything_it_draws_at_every_size(tmp_path, size):
    ctx, *_ = _make_ctx(tmp_path)
    ctx.spectrum = _loud
    ctx.detachable = True
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=size) as pilot:
        await pilot.pause(0.3)
        assert app.fatal_error is None
        screen = app.screen.region
        shown = [b for b in app.query("#actions Button") if b.display]
        assert {"btn-help", "btn-quit"} <= {b.id for b in shown}
        for widget in [*shown, *(p for p in app.query("Pill") if p.display)]:
            assert widget.region.width > 0
            assert screen.contains_region(widget.region), widget
        view = app.query_one("#hero-spectrum", SpectrumView)
        assert view.animating
        assert any("█" in row for row in view._rows)
        assert app.query_one("#hero").region.contains_region(view.region)
        assert app.query_one("#main").max_scroll_y == 0


@pytest.mark.asyncio
async def test_visualizer_follows_playback_and_stops_costing_anything(tmp_path):
    ctx, _config, _idle, state = _make_ctx(tmp_path)
    calls: list[int] = []

    def source(bands: int):
        calls.append(bands)
        return _loud(bands)

    ctx.spectrum = source
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause(0.3)
        view = app.query_one("#hero-spectrum", SpectrumView)
        assert view.animating and calls

        # Covered by a dialog: frames are skipped
        await pilot.press("question_mark")
        await pilot.pause(0.1)
        assert isinstance(app.screen, HelpScreen)
        before = len(calls)
        await pilot.pause(0.2)
        assert len(calls) == before
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert len(calls) > before

        # Paused: the bars fall, then the timer goes away
        state.set_paused()
        await pilot.pause(2.0)
        assert not view.animating
        assert view.display is True
        assert not any("█" in row for row in view._rows)
        before = len(calls)
        await pilot.pause(0.2)
        assert len(calls) == before

        # Resumed
        state.set_now_playing({"title": "Pulse", "artist": "Synth", "album": "Wave"}, None)
        await pilot.pause(0.5)
        assert view.animating

        # V hides and restores it, a stopped session hides it
        await pilot.press("v")
        await pilot.pause()
        assert view.display is False
        await pilot.press("v")
        await pilot.pause()
        assert view.display is True
        state.set_idle()
        await pilot.pause(0.5)
        assert view.display is False
        assert app.fatal_error is None


@pytest.mark.asyncio
async def test_details_toggle_and_missing_or_broken_spectrum_source(tmp_path):
    ctx, *_ = _make_ctx(tmp_path)  # no embedded receiver: ctx.spectrum is None
    app = AirPlayPresenceApp(ctx)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.query_one("#hero-spectrum").display is False
        assert app.query_one("#btn-visualizer").display is False
        await pilot.press("v")
        assert app.show_visualizer is True
        assert app.query_one("#cards").display is False
        await pilot.press("s")
        await pilot.pause()
        assert app.query_one("#cards").display is True
        await pilot.press("s")
        await pilot.pause()
        assert app.query_one("#cards").display is False

    def broken(_bands: int):
        raise RuntimeError("boom")

    (tmp_path / "second").mkdir()
    ctx2, *_ = _make_ctx(tmp_path / "second")
    ctx2.spectrum = broken
    app2 = AirPlayPresenceApp(ctx2)
    async with app2.run_test(size=(120, 36)) as pilot:
        await pilot.pause(0.5)
        assert app2.fatal_error is None
        assert app2.query_one("#hero-spectrum", SpectrumView).source is None
