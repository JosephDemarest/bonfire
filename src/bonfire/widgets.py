"""The overview cockpit, the tab strip and the footer rail."""

from __future__ import annotations

import math
import time
from collections import deque
from typing import TYPE_CHECKING, cast

from rich.markup import escape as esc
from textual.app import ComposeResult
from textual.containers import Grid, VerticalScroll
from textual.widgets import Static

from bonfire.activity import ActivityStore, SharedActivity
from bonfire.charts import Canvas, bar, sparkline, sparkline_markup
from bonfire.formatting import ago, column, compact, money, short_model
from bonfire.metrics import Metrics, day_window
from bonfire.tailer import TickEvent
from bonfire.theme import MOCHA, agent_color, ascii_marks, blend, glyph
from bonfire.views import VIEWS

if TYPE_CHECKING:
    from bonfire.app import Bonfire


class StatTile(Static):
    """One headline number with a label and an optional trailing note."""

    def __init__(
        self, label: str, value: str, note: str = "", color: str = MOCHA["text"], **kw
    ) -> None:
        super().__init__(**kw)
        self.label, self.value, self.note, self.color = label, value, note, color

    def render(self) -> str:
        head = f"[{MOCHA['overlay1']}]{self.label}[/]"
        val = f"[b {self.color}]{self.value}[/]"
        return f"{head}\n{val}\n[{MOCHA['overlay0']}]{self.note}[/]"


class SparkRail(Static):
    """Persistent footer furniture: a sparkline per harness, plus streaks and
    the day-over-day delta.

    It gets one line and the harness count is not fixed, so it budgets its
    width: the sparklines shrink first, then the rightmost harnesses drop off. The today/streak tail
    never does. That tail is the part read at a glance, and it sits at the far
    right, so an unbudgeted rail clips exactly the thing worth keeping.
    """

    FULL_SPAN = 30  # days of history when there is room for all of it
    MIN_SPAN = 8  # narrower than this a sparkline says nothing
    GAP = 3  # spaces between harnesses, and before the tail

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.metrics: Metrics | None = None
        self.ascii_mode = False

    def update_metrics(self, m: Metrics, ascii_mode: bool) -> None:
        self.metrics, self.ascii_mode = m, ascii_mode
        self.refresh()

    def _budget(self, names: list[str], budget: int) -> tuple[int, int]:
        """How many harnesses fit, and at what sparkline width.

        Shrinks the sparklines as far as MIN_SPAN before it starts dropping
        harnesses, since a short sparkline still shows the shape of a week.
        """
        span, count = self.FULL_SPAN, len(names)
        while count:
            width = (
                sum(len(x) + 1 + span for x in names[:count]) + self.GAP * count
            )  # one gap each, including before the tail
            if width <= budget:
                return span, count
            if span > self.MIN_SPAN:
                span -= 1
            else:
                count -= 1
        return span, 0

    def render(self) -> str:
        m = self.metrics
        if m is None:
            return ""

        delta = m.today_cost - m.yesterday_cost
        if abs(delta) < 0.005:
            arrow, dcol = glyph("flat", self.ascii_mode), MOCHA["overlay1"]
        elif delta > 0:
            arrow, dcol = glyph("up", self.ascii_mode), MOCHA["red"]
        else:
            arrow, dcol = glyph("down", self.ascii_mode), MOCHA["green"]

        # Measured from the same pieces the markup is built from, so the
        # budget cannot drift away from what actually gets drawn.
        today, gap, streak = money(m.today_cost), money(abs(delta)), f"{m.streak_current}d"
        tail_width = len(f"today {today} {arrow} {gap}   streak {streak}/{m.streak_best}d best")
        tail = (
            f"[{MOCHA['overlay1']}]today[/] [b]{today}[/] "
            f"[{dcol}]{arrow} {gap}[/]   "
            f"[{MOCHA['overlay1']}]streak[/] [b {MOCHA['yellow']}]{streak}[/]"
            f"[{MOCHA['overlay0']}]/{m.streak_best}d best[/]"
        )

        names = [a.name[:6] for a in m.agents]
        span, count = self._budget(names, (self.size.width or 120) - tail_width)
        parts = []
        for a, name in list(zip(m.agents, names))[:count]:
            col = agent_color(a.name)
            spark = sparkline_markup(a.series[-span:], col, self.ascii_mode)
            parts.append(f"[{col}]{name}[/] {spark}")
        return (" " * self.GAP).join(parts) + (" " * self.GAP if parts else "") + tail


class Instrument(Static):
    """A mounted cockpit surface; drawing never reads logs or runs ccusage."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.metrics = Metrics()
        self.activity: ActivityStore | SharedActivity | None = None
        self.ascii_mode = False
        self.now = 0.0
        self.phase = 0.0
        self.motion = "off"
        self.pulse = 0.0

    def render(self) -> str:
        text = self.render_instrument()
        return ascii_marks(text) if self.ascii_mode else text

    def render_instrument(self) -> str:
        return ""

    def update_state(
        self,
        m: Metrics,
        activity: ActivityStore | SharedActivity,
        now: float,
        ascii_mode: bool,
        motion: str,
    ) -> None:
        self.metrics, self.activity, self.now = m, activity, now
        self.ascii_mode, self.motion = ascii_mode, motion
        self.refresh()


class ActivityChart(Instrument):
    """Five-minute output traces. The y axis is output tokens per 5s bucket."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.target: dict[str, list[float]] = {}
        self.previous: dict[str, list[float]] = {}
        self.changed_at = 0.0
        self.progress = 1.0

    def update_state(self, m, activity, now, ascii_mode, motion) -> None:
        names = sorted(activity.harnesses, key=lambda n: -activity.recent_output(now, n))[:6]
        target = {n: activity.series(n, now) for n in names}
        if target != self.target:
            self.previous = self.target or target
            self.target = target
            self.changed_at = time.monotonic()
            self.progress = 1.0 if motion == "off" else 0.0
        super().update_state(m, activity, now, ascii_mode, motion)

    def render_instrument(self) -> str:
        a = self.activity
        width = max(12, self.content_size.width - 8)
        height = max(3, self.content_size.height - 5)
        if a is None:
            return "Waiting for recorded responses..."
        series = {}
        t = self.progress
        for name, values in self.target.items():
            old = self.previous.get(name, values)
            series[name] = [x + (y - x) * t for x, y in zip(old, values)]
        peak = max((max(v, default=0) for v in self.target.values()), default=0)
        peak = max(1, peak)
        canvas = Canvas(width, height)
        for y in (0, height // 2, height - 1):
            canvas.text(0, y, ("." if self.ascii_mode else "·") * width, MOCHA["surface1"])
        # Unknown time is hatched instead of inventing a flat history.
        known = max(0.0, min(300.0, self.now - a.coverage_start))
        unknown = min(width, int(width * (1 - known / 300)))
        for x in range(unknown):
            if x % 3 == 0:
                for y in range(height):
                    canvas.text(x, y, ":", MOCHA["surface0"])
        for name, values in reversed(list(series.items())):
            color = agent_color(name)
            last = None
            for x in range(width):
                start = min(59, x * 60 // width)
                end = min(60, math.ceil((x + 1) * 60 / width))
                # Preserve peaks and the newest bucket when the terminal is narrow.
                value = max(values[start : max(start + 1, end)])
                if x < unknown and value == 0:
                    last = None
                    continue
                color = blend(
                    agent_color(name),
                    MOCHA["base"],
                    (1 - x / max(1, width - 1)) * (0.2 if self.motion == "spectacle" else 0.5),
                )
                y = height - 1 - round(min(1, value / peak) * (height - 1))
                if last is not None:
                    old_y = last
                    for yi in range(min(old_y, y), max(old_y, y) + 1):
                        canvas.text(x, yi, "|" if self.ascii_mode else "│", color)
                canvas.text(x, y, "*" if self.ascii_mode else "•", color)
                last = y
        if self.motion == "spectacle":
            scan = int(self.phase * 9) % width
            for y in range(height):
                canvas.text(scan, y, ":" if self.ascii_mode else "┆", MOCHA["surface2"])
        lines = canvas.render().splitlines()
        chart = []
        for y, line in enumerate(lines):
            label = compact(peak) if y == 0 else ("0" if y == height - 1 else "")
            chart.append(f"[{MOCHA['overlay0']}]{label:>6} [/]" + line)
        legend = "  ".join(f"[{agent_color(n)}]{esc(n)}[/]" for n in series)
        axis = "-5m" + " " * max(0, width - 6) + "now"
        return (
            f"[b]{compact(a.output_rate(self.now))}[/] output/min "
            f"[{MOCHA['overlay0']}]  recorded responses / 60s[/]\n"
            + "\n".join(chart)
            + f"\n       [{MOCHA['overlay0']}]{axis}[/]\n{legend}\n"
            + f"[{MOCHA['overlay0']}]5s buckets · {esc(a.coverage_label(self.now))}[/]"
        )


class HarnessRoster(Instrument):
    def render_instrument(self) -> str:
        a = self.activity
        if a is None:
            return "No observations yet"
        observed = {r["harness"]: r for r in a.roster(self.now)}
        names = list(dict.fromkeys([x.name for x in self.metrics.agents] + list(observed)))
        selected = getattr(self.app, "harness_filter", None) if self.is_mounted else None
        if isinstance(selected, str):
            names = [selected]
        name_w = column(names, 10)
        lines = []
        for name in names:
            row = observed.get(name)
            col = agent_color(name)
            if row and row["last_at"] is not None:
                age = max(0, self.now - row["last_at"])
                state = "recent activity" if age < 15 else "quiet"
                last = ago(age)
                model = short_model(row["model"])
                rate = compact(row["output_60s"])
                spark = sparkline(a.series(name, self.now)[-12:], self.ascii_mode)
            else:
                state, last, model, rate, spark = "unobserved", "no live feed", "", "--", ""
            dot = "*" if self.ascii_mode else "●"
            lines.append(f"[{col}]{dot} {esc(name):<{name_w}}[/] [b]{rate:>6}[/] out/min")
            lines.append(f"[{MOCHA['overlay0']}]{state} · {last}[/]")
            if model:
                lines.append(f"[{col}]{spark}[/] [{MOCHA['subtext0']}]{esc(model)}[/]")
            lines.append("")
        return "\n".join(lines) if lines else "Waiting for observations"


class ResponseFeed(Instrument):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.events: deque[TickEvent] = deque(maxlen=400)
        self.pulse_ids: set = set()

    def render_instrument(self) -> str:
        if not self.events:
            return f"[{MOCHA['overlay0']}]Awaiting recorded responses.\nQuiet is a valid state.[/]"
        lines = []
        narrow = self.content_size.width < 60
        count = max(2, (self.content_size.height - 1) // (2 if narrow else 1))
        recent = sorted(self.events, key=lambda e: e.when, reverse=True)[:count]
        name_w = column((e.harness for e in recent), 8)
        for e in recent:
            col = agent_color(e.harness)
            fresh = (
                self.motion != "off"
                and (e.event_id or id(e)) in self.pulse_ids
                and 0 <= self.now - e.when.timestamp() <= 4
            )
            marker = ">" if fresh else " "
            stamp = e.when.strftime("%H:%M:%S")
            model = short_model(e.model)
            if narrow:
                lines.append(
                    f"[{MOCHA['overlay0']}]{stamp}[/] [{col}]{marker} {esc(e.harness)}[/]"
                    f"  [b]{compact(e.output)}[/] out"
                )
                lines.append(
                    f"  [{MOCHA['subtext0']}]{esc(model[: max(10, self.content_size.width - 3)])}[/]"
                )
            else:
                room = max(10, self.content_size.width - 30 - name_w)
                lines.append(
                    f"[{MOCHA['overlay0']}]{stamp}[/] [{col}]{marker} {esc(e.harness):<{name_w}}[/] "
                    f"[{MOCHA['subtext0']}]{esc(model[:room]):<{room}}[/] "
                    f"[b]{compact(e.output):>7}[/] out"
                )
        return "\n".join(lines)


class HistorySummary(Instrument):
    def render_instrument(self) -> str:
        m = self.metrics
        if not m.days:
            return "No aggregate history available"
        w = max(12, min(60, self.content_size.width - 2))
        vals = day_window(m.days, m.by_day, n=30)
        cols = [vals[min(29, int(i * 30 / w))] for i in range(w)]
        spark = sparkline_markup(cols, MOCHA["sky"], self.ascii_mode)
        lines = [spark, f"[{MOCHA['overlay0']}]30 days · API estimates[/]", ""]
        peak = max((x.cost for x in m.agents), default=1) or 1
        top = sorted(m.agents, key=lambda x: -x.cost)[:4]
        name_w = column((x.name for x in top), 9)
        for x in top:
            bw = max(5, self.content_size.width - 16 - name_w)
            filled, empty = bar(x.cost / peak, bw)
            if self.ascii_mode:
                filled, empty = "#" * len(filled), "." * len(empty)
            lines.append(
                f"[{agent_color(x.name)}]{esc(x.name):<{name_w}} {filled}[/]"
                f"[{MOCHA['surface1']}]{empty}[/] {money(x.cost):>10}"
            )
        return "\n".join(lines)


class Overview(VerticalScroll):
    """Mission control: exact summaries and observed activity on one screen."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.metrics = Metrics()
        self.ascii_mode = False

    def compose(self) -> ComposeResult:
        with Grid(id="tiles"):
            for label in ("TODAY", "LIFETIME", "OUTPUT / MIN", "CACHE SHARE", "TOKENS", "SESSIONS"):
                yield StatTile(label, "--")
        with Grid(id="cockpit"):
            chart = ActivityChart(id="activity-chart")
            chart.border_title = "01 / OUTPUT TELEMETRY"
            yield chart
            roster = HarnessRoster(id="roster")
            roster.border_title = "02 / HARNESS ROSTER"
            yield roster
            feed = ResponseFeed(id="response-feed")
            feed.border_title = "03 / RESPONSE FEED"
            yield feed
            history = HistorySummary(id="history-summary")
            history.border_title = "04 / HISTORY"
            yield history

    def update_metrics(self, m: Metrics, ascii_mode: bool) -> None:
        self.metrics, self.ascii_mode = m, ascii_mode
        self.update_activity()

    def update_activity(self) -> None:
        if not self.is_mounted:
            return
        app = cast("Bonfire", self.app)
        m, now = self.metrics, time.time()
        values = [
            (money(m.today_cost), "API estimate"),
            (money(m.total_cost), "API estimate"),
            (compact(app.activity.output_rate(now)), "recorded / 60s"),
            (f"{m.cache_share * 100:.1f}%", "of input-side tokens"),
            (compact(m.total_tokens), "all recorded usage"),
            (str(m.session_count), f"{len(m.days)} observed days"),
        ]
        if app.snapshot.empty:
            values = [
                ("--", "aggregates unavailable") if i != 2 else v for i, v in enumerate(values)
            ]
        for tile, (value, note) in zip(self.query(StatTile), values):
            if (tile.value, tile.note, tile.color) != (value, note, MOCHA["text"]):
                tile.value, tile.note, tile.color = value, note, MOCHA["text"]
                tile.refresh()
        for inst in self.query(Instrument):
            if (
                isinstance(inst, HistorySummary)
                and inst.metrics is m
                and inst.ascii_mode == self.ascii_mode
            ):
                continue
            inst.update_state(m, app.activity, now, self.ascii_mode, app.motion_mode)


class TabStrip(Static):
    """The row of view names. Sizes itself, so it reflows on its own width.

    Reading the App's width here gave a stale value during resize, which left
    a 105-character strip inside a 70-column terminal.
    """

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.index = 0
        self.ascii_mode = False

    def render(self) -> str:
        labels = [view.label for view in VIEWS]
        keys = [view.hotkey for view in VIEWS]
        budget = max(20, (self.size.width or 120) - 2)

        numbered = sum(len(k) + len(t) + 4 for k, t in zip(keys, labels))
        if numbered <= budget:
            return " ".join(
                f"[b {MOCHA['crust']} on {MOCHA['sky']}] {key} {label} [/]"
                if i == self.index
                else f"[{MOCHA['surface2']}] {key} [/][{MOCHA['overlay1']}]{label} [/]"
                for i, (key, label) in enumerate(zip(keys, labels))
            )

        bare = sum(len(t) + 2 for t in labels)
        if bare <= budget:
            return " ".join(
                f"[b {MOCHA['crust']} on {MOCHA['sky']}] {t} [/]"
                if i == self.index
                else f"[{MOCHA['overlay1']}]{t}[/]"
                for i, t in enumerate(labels)
            )

        # Too narrow for a strip: say where we are and how to move.
        arrow = "->" if self.ascii_mode else "→"
        return (
            f"[b {MOCHA['crust']} on {MOCHA['sky']}] "
            f"{labels[self.index]} [/] "
            f"[{MOCHA['overlay0']}]{self.index + 1}/{len(VIEWS)}  "
            f"tab {arrow}[/]"
        )
