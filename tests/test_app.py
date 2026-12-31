"""The mounted app, driven headless: layout, motion, navigation and shutdown."""

from __future__ import annotations

import asyncio
import copy
import time
from unittest.mock import patch

import pytest
from helpers import burst_events, deliver, screen_lines, steady_events, visible
from rich.cells import cell_len
from textual.widgets import ContentSwitcher

import bonfire.app
from bonfire.activity import ActivityStore
from bonfire.app import Bonfire
from bonfire.demo import DemoClient
from bonfire.metrics import Metrics, build_metrics
from bonfire.panels import PANELS, Panel, Ticker
from bonfire.views import VIEWS
from bonfire.widgets import ActivityChart, Overview, ResponseFeed, SparkRail, StatTile, TabStrip


def metric_totals(metrics: Metrics) -> tuple:
    return (
        metrics.total_cost,
        metrics.total_tokens,
        metrics.input_tokens,
        metrics.output_tokens,
        metrics.cache_read,
        metrics.cache_create,
    )


async def test_shell_reflows_and_every_view_is_reachable(make_app):
    app = make_app(motion="off")
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause()
        assert not app.snapshot.empty, "data reached the app"
        assert len(app.query_one("#tiles").children) == 6, "stat tiles mounted"
        rendered = str(app.query_one(SparkRail).render())
        assert "streak" in rendered and "today" in rendered

        # Every width: the breakpoint class must land and nothing may crash.
        for w, h, expected in (
            (60, 24, "-narrow"),
            (100, 30, "-medium"),
            (160, 45, "-wide"),
            (200, 50, "-wide"),
        ):
            await pilot.resize_terminal(w, h)
            await pilot.pause()
            assert expected in app.screen.classes, f"width {w} applies {expected}"

        await pilot.resize_terminal(170, 44)
        await pilot.pause()
        for _ in VIEWS:
            await pilot.press("tab")
            await pilot.pause()
        assert app.view_index == 0, "tabbed through all views and returned"
        for index, view in enumerate(VIEWS):
            await pilot.press(view.jump)
            await pilot.pause()
            assert app.view_index == index, f"key {view.jump!r} jumps to {view.key}"

        await pilot.press("a")
        await pilot.pause()
        assert app.ascii_mode is True
        stray = {c for c in str(app.query_one(SparkRail).render()) if ord(c) > 127}
        assert not stray, "ascii rail is pure ASCII"
        await pilot.press("a")
        await pilot.pause()
        assert app.ascii_mode is False


def test_every_view_is_registered_once():
    assert [view.key for view in VIEWS] == ["overview", *PANELS]
    assert len({view.jump for view in VIEWS}) == len(VIEWS), "every view has its own jump key"
    assert all(view.label for view in VIEWS), "every view has a short label"


async def test_strip_and_rail_fit_every_width(make_app):
    app = make_app(motion="off")
    async with app.run_test(size=(170, 44)) as pilot:
        # The strip is the only thing that makes eleven views discoverable, so
        # it must never overflow its terminal at any width.
        strip = app.query_one(TabStrip)
        forms, rails = set(), set()
        for w in (200, 170, 140, 120, 100, 80, 60, 40):
            await pilot.resize_terminal(w, 40)
            await pilot.pause()
            text = visible(strip.render()).strip()
            assert len(text) <= w, f"tab strip fits {w} cols"
            # The rail carries one sparkline per harness on one line, so it has
            # to budget, and the today/streak tail is what must survive.
            rail = visible(app.query_one(SparkRail).render()).strip()
            if w >= 80:  # narrower than this the rail is hidden by CSS
                assert len(rail) <= w, f"spark rail fits {w} cols"
                assert "today" in rail and "streak" in rail, f"rail keeps its tail at {w} cols"
                rails.add(len(rail))
            forms.add("numbered" if "1 overview" in text else "compact" if "/" in text else "bare")
        assert forms == {"numbered", "bare", "compact"}, "the strip has three layouts"
        assert len(rails) > 1, "the rail reflows rather than clipping"


@pytest.mark.parametrize("size", [(70, 24), (80, 24), (100, 30), (120, 34), (140, 40), (220, 60)])
async def test_every_panel_renders(make_app, size):
    app = make_app(motion="off")
    async with app.run_test(size=size) as pilot:
        deliver(app, steady_events(time.time()), initial=True)
        for ascii_mode in (False, True):
            app.ascii_mode = ascii_mode
            for key in PANELS:
                app.query_one(ContentSwitcher).current = key
                await pilot.pause()
                text = str(app.query_one(f"#{key}", Panel).render())
                assert len(text) > 40, f"{key} at {size}, ascii={ascii_mode}"


async def test_snapshot_and_live_events_stay_independent(make_app, snapshot):
    app = make_app(motion="lively")
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause(0.05)
        expected = metric_totals(build_metrics(snapshot))
        assert metric_totals(app.metrics) == expected, "snapshot totals reach UI unchanged"
        tiles = tuple(app.query(StatTile))
        for generation in range(3):
            updated = copy.deepcopy(snapshot)
            updated.fetched_at += generation
            app.snapshot = updated
            await pilot.pause(0.01)
        assert tuple(app.query(StatTile)) == tiles, "tiles survive snapshot refreshes"
        assert metric_totals(app.metrics) == expected

        anchor = time.time()
        pulse_before = app._pulse_until
        history = steady_events(anchor)
        deliver(app, history, initial=True)
        await pilot.pause(0.01)
        assert app._pulse_until == pulse_before, "startup backfill creates no arrival pulse"
        assert app.activity.recent_output(anchor) == sum(e.output for e in history)
        rate = sum(e.output for e in history if anchor - 60 < e.when.timestamp() <= anchor)
        assert app.activity.output_rate(anchor) == rate, "output/min is the exact 60-second sum"
        chart = visible(app.query_one(ActivityChart).render())
        assert chart.count("•") > 5, "known startup events are visible in the chart"
        deliver(app, history)
        assert app.activity.recent_output(anchor) == sum(e.output for e in history), (
            "redelivered identified events do not inflate activity"
        )

        # Deliberately more than the display's 400 records in one window.
        deliver(app, burst_events(time.time(), 520))
        await pilot.pause(0.01)
        assert app.activity.turns(time.time()) > Ticker.MAX_ROWS, "counters outlive the display cap"
        assert len(app.query_one("#ticker", Ticker).events) == Ticker.MAX_ROWS
        assert time.monotonic() < app._pulse_until < time.monotonic() + 10, "the pulse is finite"
        assert metric_totals(app.metrics) == expected, "the live feed never changes aggregates"


async def test_motion_uses_one_bounded_timer(make_app):
    app = make_app(motion="lively")
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause(0.05)
        deliver(app, burst_events(time.time(), 20))
        before_metrics = app.metrics
        rebuilt = AssertionError("animation rebuilt historical metrics")
        with patch.object(bonfire.app, "build_metrics", side_effect=rebuilt):
            for _ in range(8):
                app._animate_frame()
            app.action_jump(3)
            app._animate_frame()
            app.action_jump(0)
        assert app.metrics is before_metrics, "animation and navigation reuse cached metrics"

        timer = app._frame_timer
        assert timer is not None
        for _ in range(9):
            app.action_toggle_motion()
            await pilot.pause(0.001)
        assert app._frame_timer is timer, "motion cycling retains one custom timer"
        assert app.motion_mode == "lively", "three complete cycles return to Lively"

        # Off must pause the timer immediately, even during an arrival effect.
        while app.motion_mode != "off":
            app.action_toggle_motion()
        await pilot.pause(0.06)  # drain the one timer event queued before Off
        frame_count = app.frame_calls
        await asyncio.sleep(0.18)
        assert app.frame_calls == frame_count, "Off stops animation callbacks"
        assert not timer._active.is_set(), "Off pauses the animation timer"

        app.action_toggle_motion()  # off -> lively
        app._pulse_until = app._transition_until = 0
        app._animate_frame()
        await asyncio.sleep(0.1)
        assert not timer._active.is_set(), "quiet Lively settles its timer"

        app.action_toggle_motion()  # lively -> spectacle
        before, start = app.frame_calls, time.perf_counter()
        await asyncio.sleep(0.31)
        wall = time.perf_counter() - start
        assert app.frame_calls - before <= int(wall * 20) + 1, "animation is limited to 20 fps"


async def test_keys(make_app):
    app = make_app(motion="off")
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.press("minus", "tab")
        assert app.view_index == 0, "tab wraps to overview"
        await pilot.press("shift+tab")
        assert app.view_index == len(VIEWS) - 1, "previous view wraps to last"
        await pilot.press("m")
        assert app.motion_mode == "lively", "m cycles motion through the binding"

        await pilot.resize_terminal(60, 18)
        app.action_jump(1)
        app.action_jump(0)
        overview = app.query_one(Overview)
        overview.scroll_home(animate=False)
        await pilot.pause(0.02)
        await pilot.press("pagedown")
        await pilot.pause(0.25)
        assert overview.scroll_y > 0, "the stacked overview scrolls from the keyboard"


async def test_narrow_chart_keeps_the_latest_bucket(make_app):
    """One event in the last of sixty bins must survive a 60-column projection."""
    app = make_app(motion="off")
    async with app.run_test(size=(60, 18)) as pilot:
        await pilot.pause(0.05)
        anchor = 1_900_000_002.0
        activity = ActivityStore(started_at=anchor - 300)
        activity.ingest(burst_events(anchor, 1), anchor, initial=True)
        chart = app.query_one(ActivityChart)
        chart.update_state(app.metrics, activity, anchor, True, "off")
        chart.progress = 1.0
        assert "*" in visible(chart.render()).splitlines()[1]


async def test_header_is_right_during_a_resize(make_app, snapshot):
    """A narrow header must be right immediately, without a later status tick."""
    snapshot.sections["totals"]["unpricedModels"] = [f"unknown-{i}" for i in range(8)]
    app = make_app(motion="off")
    # The timer captures the status callback at mount. Disable it first so it
    # cannot accidentally repair a stale header.
    with patch.object(app, "_status_tick"):
        async with app.run_test(size=(160, 44)) as pilot:
            await pilot.pause(0.04)
            assert "BONFIRE / MISSION CONTROL" in screen_lines(app)[0].text
            await pilot.resize_terminal(60, 18)
            await pilot.pause(0.03)
            header = [strip.text.strip() for strip in screen_lines(app)[:3]]
            assert header[0] == "BONFIRE / CONTROL  Overview  M:off"
            assert header[1].endswith("/ feed waiting")
            assert header[2] == "8 unpriced models", "warnings get their own line"
            width = app.query_one("#topbar").content_size.width
            assert all(cell_len(line) <= width for line in header)


async def test_late_callbacks_are_ignored_during_shutdown(make_app):
    """Timers and workers can still fire while Textual removes its widgets."""
    app = make_app(motion="spectacle")
    close_all = app._close_all
    failures: list[str] = []
    probed = False

    async def close_then_probe():
        # App._shutdown sets is_running False before awaiting this method. The
        # app stays mounted until after its children are removed.
        nonlocal probed
        await close_all()
        probed = app.is_mounted and not app.is_running and not list(app.query(ActivityChart))
        late = AssertionError("late callback queried removed widgets")
        with patch.object(app, "query_one", side_effect=late):
            for label, callback in (
                ("animation", app._animate_frame),
                ("motion scheduling", app._sync_motion),
                ("status refresh", app._status_tick),
                ("aggregate repaint", app._render_all),
                ("header watcher", app._paint_topbar),
                ("worker delivery", lambda: app._deliver_ticks([], {})),
            ):
                try:
                    callback()
                except Exception as error:
                    failures.append(f"{label}: {error!r}")
        if app._frame_timer is None or app._frame_timer._active.is_set():
            failures.append("the animation timer is still running")

    with patch.object(app, "_close_all", close_then_probe):
        async with app.run_test(size=(160, 44)) as pilot:
            await pilot.pause(0.08)
            deliver(app, burst_events(time.time(), 4))
            await pilot.pause(0.06)
    assert probed, "the probe ran after the widgets were removed"
    assert not failures


@pytest.mark.parametrize("width", [60, 100, 160, 200])
@pytest.mark.parametrize("ascii_mode", [False, True], ids=["glyph", "ascii"])
@pytest.mark.parametrize("motion", ["lively", "spectacle", "off"])
async def test_composed_screen_matrix(make_app, motion, ascii_mode, width):
    """Inspect the composed terminal, not just render(): 528 screens in all."""
    app = make_app(motion=motion, ascii_mode=ascii_mode)
    async with app.run_test(size=(width, 44)) as pilot:
        await pilot.pause(0.03)
        deliver(app, steady_events(time.time()), initial=True)
        for height in (18, 44):
            await pilot.resize_terminal(width, height)
            await pilot.pause(0.04)  # allow a full layout frame after resize
            for index, view in enumerate(VIEWS):
                where = f"{view.key} at {width}x{height}"
                app.action_jump(index)
                await pilot.pause(0.03)  # allow the newly visible panel to lay out
                strips = screen_lines(app)
                text = "\n".join(strip.text for strip in strips)
                assert len(strips) == height, where
                assert all(strip.cell_length == width for strip in strips), where
                assert "bonfire" in text.lower(), where
                assert len(text.strip()) >= 60, f"{where}: screen unexpectedly empty"
                assert app.query_one(ContentSwitcher).current == view.key, where
                if ascii_mode:
                    assert not any(0xE000 <= ord(c) <= 0xF8FF for c in text), where
                if view.key == "overview":
                    continue
                panel = app.query_one(f"#{view.key}", Panel)
                # ContentSwitcher visibility can precede its layout frame.
                for _ in range(5):
                    if panel.content_size.width > 0:
                        break
                    await pilot.pause(0.02)
                rendered = visible(panel.render())
                assert len(rendered.strip()) >= 12, f"{where}: empty panel"
                assert not panel.show_horizontal_scrollbar, where
                for line in rendered.splitlines():
                    if "█" in line or "░" in line:
                        assert cell_len(line) <= panel.content_size.width, f"{where}: {line!r}"


async def test_demo_runs_through_the_real_collector():
    """`bonfire --demo` is labelled, populated and never reads the disk cache."""
    unread = AssertionError("the demo read the real cache")
    with patch.object(bonfire.app, "load_cached", side_effect=unread):
        app = Bonfire(motion="off", client=DemoClient(), banner="DEMO DATA")
        async with app.run_test(size=(170, 46)) as pilot:
            deadline = time.monotonic() + 5
            while app._collector_pid is None and time.monotonic() < deadline:
                await pilot.pause(0.05)
            await pilot.pause(0.1)
            assert "DEMO DATA" in screen_lines(app)[0].text
            assert not app.snapshot.empty and app.snapshot.error is None
            assert app.activity.output_rate(time.time()) > 0
            assert app.query_one(ResponseFeed).events
