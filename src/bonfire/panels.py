"""The ten full-screen views behind the overview."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from rich.markup import escape as esc
from textual.widgets import Static

from bonfire.charts import (
    Canvas,
    bar,
    bucket_of,
    cell_span,
    quantile_buckets,
    sparkline_markup,
    squarify,
)
from bonfire.formatting import column, compact, money, short_model, split_tag
from bonfire.metrics import AgentStat, Metrics
from bonfire.tailer import TickEvent
from bonfire.theme import (
    BAR_FULL,
    MOCHA,
    MODEL_PALETTE,
    agent_color,
    ascii_marks,
    blend,
    glyph,
    heat_ramp,
)

if TYPE_CHECKING:
    from bonfire.app import Bonfire


class Panel(Static):
    """Base for a full view: holds metrics, redraws on demand."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.metrics: Metrics | None = None
        self.ascii_mode = False
        self.motion_progress = 1.0

    def render(self) -> str:
        text = self.render_panel()
        return ascii_marks(text) if self.ascii_mode else text

    def render_panel(self) -> str:
        return ""

    def update_metrics(self, m: Metrics, ascii_mode: bool) -> None:
        self.metrics, self.ascii_mode = m, ascii_mode
        self.refresh()

    def meter_bar(self, fraction: float, width: int) -> tuple[str, str]:
        filled, empty = bar(fraction * self.motion_progress, width)
        return ("#" * len(filled), "." * len(empty)) if self.ascii_mode else (filled, empty)

    def readouts(self, items: list[tuple[str, str]]) -> str:
        width = self.content_size.width or 120
        if width < 75:
            return "\n".join(
                f"[{MOCHA['overlay0']}]{label:<19}[/] [b]{value}[/]" for label, value in items
            )
        cell = max(20, width // max(1, len(items)))
        return (
            "".join(f"[{MOCHA['overlay0']}]{label:<{cell}}[/]" for label, _ in items)
            + "\n"
            + "".join(f"[b]{value:<{cell}}[/]" for _, value in items)
        )

    def heading(self, icon: str, title: str, sub: str = "") -> str:
        head = f"[b {MOCHA['sky']}]{glyph(icon, self.ascii_mode)}  {title}[/]"
        return head + (f"   [{MOCHA['overlay0']}]{sub}[/]" if sub else "")


class CalendarHeatmap(Panel):
    """Daily spend as a contributions-style grid: weekdays down, weeks across."""

    MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    DOW = ["Mon", "", "Wed", "", "Fri", "", "Sun"]

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.days:
            return f"[{MOCHA['overlay0']}]no daily data[/]"

        first, last = date.fromisoformat(m.days[0]), date.fromisoformat(m.days[-1])
        start = first - timedelta(days=first.weekday())  # back up to a Monday
        weeks = (last - start).days // 7 + 1

        avail = max(20, self.size.width - 8)
        # Terminal cells are roughly twice as tall as wide, so two columns per
        # day is the square-looking default; widen only when there is room.
        cell = max(1, min(6, avail // max(1, weeks)))
        if weeks * cell > avail:  # still too wide - show only the recent tail
            weeks = avail // cell
            start = last - timedelta(days=last.weekday()) - timedelta(weeks=weeks - 1)

        ramp = heat_ramp()
        cuts = quantile_buckets(list(m.by_day.values()), len(ramp) - 1)

        scale_y = max(1, min(2, cell // 2))
        canvas = Canvas(weeks * cell, 7 * scale_y)
        for w in range(weeks):
            for d in range(7):
                day = start + timedelta(weeks=w, days=d)
                if day > last or day < first:
                    continue
                level = bucket_of(m.by_day.get(day.isoformat(), 0.0), cuts)
                canvas.fill(w * cell, d * scale_y, cell, scale_y, ramp[level])

        # Month labels sit above the week in which the month begins.
        label_row = [" "] * (weeks * cell)
        seen: set[tuple[int, int]] = set()
        for w in range(weeks):
            monday = start + timedelta(weeks=w)
            key = (monday.year, monday.month)
            if key in seen or monday > last:
                continue
            seen.add(key)
            name = self.MONTHS[monday.month - 1]
            for i, ch in enumerate(name):
                if w * cell + i < len(label_row):
                    label_row[w * cell + i] = ch
        months = f"[{MOCHA['overlay1']}]{''.join(label_row)}[/]"

        grid = canvas.render().split("\n")
        body = "\n".join(
            f"[{MOCHA['overlay0']}]{(self.DOW[i // scale_y] if i % scale_y == 0 else ''):>3}[/] {row}"
            for i, row in enumerate(grid)
        )

        legend = "".join(cell_span("  ", c, None) for c in ramp)
        active = sum(1 for v in m.by_day.values() if v > 0)
        peak_day = max(m.by_day.items(), key=lambda kv: kv[1], default=("", 0.0))

        return (
            f"{self.heading('calendar', 'DAILY SPEND', f'{len(m.days)} days / API estimates')}\n\n"
            f"    {months}\n{body}\n\n"
            f"[{MOCHA['overlay1']}]less[/] {legend} [{MOCHA['overlay1']}]more[/]     "
            f"[{MOCHA['overlay1']}]active[/] [b]{active}[/] days     "
            f"[{MOCHA['overlay1']}]peak[/] [b {MOCHA['red']}]{money(peak_day[1])}[/] "
            f"[{MOCHA['overlay0']}]on {peak_day[0]}[/]\n"
            f"[{MOCHA['overlay0']}]shading uses quantiles, not a linear scale - "
            f"one huge day would flatten everything else[/]"
        )


class HarnessRace(Panel):
    """Cost share per harness, then a treemap of where it went by model."""

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.agents:
            return f"[{MOCHA['overlay0']}]no agent data[/]"

        total = sum(a.cost for a in m.agents) or 1.0
        peak = max(a.cost for a in m.agents) or 1.0
        name_w = column((a.name for a in m.agents), 8)
        bw = max(12, min(68, self.size.width - 41 - name_w))
        rows = []
        for a in m.agents:
            col = agent_color(a.name)
            filled, empty = self.meter_bar(a.cost / peak, bw)
            rows.append(
                f"[{col}]{a.name:<{name_w}}[/] [{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                f"[b]{money(a.cost):>10}[/] [{MOCHA['overlay1']}]{a.cost / total * 100:>5.1f}%[/] "
                f"[{MOCHA['overlay0']}]{compact(a.tokens):>7} tok[/]"
            )

        return (
            f"{self.heading('scale', 'SPEND BY HARNESS')}\n\n"
            + "\n".join(rows)
            + "\n\n"
            + self.heading("chart", "WHERE IT WENT", "area is cost, colour is harness")
            + "\n\n"
            + self._treemap()
        )

    def _treemap(self) -> str:
        m = self.metrics
        assert m is not None
        width = max(30, min(self.size.width - 8, 180))
        height = max(8, min(self.size.height - 14, 20))

        # Anything under half a percent becomes an unreadable sliver; roll the
        # tail into one cell rather than drawing dozens of 1-pixel rectangles.
        total = sum(ms.cost for ms in m.models) or 1.0
        big = [ms for ms in m.models if ms.cost / total >= 0.005]
        tail = total - sum(ms.cost for ms in big)

        values = [ms.cost for ms in big] + ([tail] if tail > 0 else [])
        labels = [(ms.name, ms.agent) for ms in big]
        if tail > 0:
            labels.append((f"{len(m.models) - len(big)} smaller models", ""))

        canvas = Canvas(width, height)
        seen_per_agent: dict[str, int] = {}
        for (x, y, w, h), (name, ag), val in zip(
            squarify(values, 0, 0, width, height), labels, values
        ):
            # Round edges rather than sizes, so neighbours agree on where they meet.
            xi, yi = round(x), round(y)
            wi, hi = round(x + w) - xi, round(y + h) - yi
            # Leave a one-cell gutter on the right and bottom. Without it,
            # neighbouring models from the same harness share a colour and
            # merge into one indistinguishable slab.
            wi, hi = max(1, wi - 1), max(1, hi - 1)
            if xi + wi > width or yi + hi > height:
                wi, hi = min(wi, width - xi), min(hi, height - yi)
            if wi < 1 or hi < 1:
                continue

            base = agent_color(ag) if ag else MOCHA["surface2"]
            # Cycle the shade within a harness so adjacent siblings differ even
            # where a gutter is too thin to read.
            n = seen_per_agent.get(ag, 0)
            seen_per_agent[ag] = n + 1
            shade = blend(base, MOCHA["base"], 0.28 + 0.14 * (n % 3))

            canvas.fill(xi, yi, wi, hi, shade)
            if wi >= 6:
                canvas.text(xi + 1, yi, short_model(name)[: wi - 2], MOCHA["crust"])
            if wi >= 10 and hi >= 2:
                canvas.text(xi + 1, yi + 1, money(val)[: wi - 2], MOCHA["crust"])
        return canvas.render()


class EfficiencyBoard(Panel):
    """What a million output tokens actually costs, model by model."""

    MIN_OUTPUT = 200_000  # below this, cost-per-million is mostly noise

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.models:
            return f"[{MOCHA['overlay0']}]no model data[/]"

        ranked = sorted(
            (ms for ms in m.models if ms.output_tokens >= self.MIN_OUTPUT),
            key=lambda ms: -ms.cost_per_m_output,
        )
        hidden = len(m.models) - len(ranked)
        if not ranked:
            return f"[{MOCHA['overlay0']}]no model cleared the volume floor[/]"

        peak = ranked[0].cost_per_m_output or 1.0
        name_w = column((ms.agent for ms in ranked), 6)
        bw = max(10, min(50, self.size.width - 66 - name_w))
        rows = []
        for ms in ranked:
            col = agent_color(ms.agent)
            filled, empty = self.meter_bar(ms.cost_per_m_output / peak, bw)
            # The same model can appear under two harnesses at very different
            # rates, so the harness has to be on the row, not just in the colour.
            label = esc(split_tag(ms.name)[1][:26])
            if 0 < self.size.width < 95:
                rows.append(
                    f"[{col}]{label}[/] [{MOCHA['overlay0']}]{esc(ms.agent)}[/]\n"
                    f"  [{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"[b]{ms.cost_per_m_output:,.2f}[/]/M out  {compact(ms.output_tokens)} out"
                )
            else:
                rows.append(
                    f"[{col}]{label:<26}[/] [{MOCHA['overlay0']}]{ms.agent:<{name_w}}[/] "
                    f"[{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"[b]{ms.cost_per_m_output:>8,.2f}[/][{MOCHA['overlay0']}]/M out[/] "
                    f"[{MOCHA['overlay1']}]{compact(ms.output_tokens):>7} out[/] "
                    f"[{MOCHA['overlay0']}]{money(ms.cost):>10}[/]"
                )

        # Free and unpriced models cost $0 per million, which is no basis for a
        # ratio: the cheapest end of the spread is the cheapest paid model.
        unpriced = set(m.unpriced_models)
        paid = [ms for ms in ranked if ms.cost_per_m_output > 0 and ms.name not in unpriced]
        if len(paid) >= 2:
            top, bot = paid[0], paid[-1]
            spread_line = (
                f"[{MOCHA['overlay1']}]spread[/] "
                f"[b {MOCHA['red']}]{top.cost_per_m_output / bot.cost_per_m_output:,.0f}x[/] "
                f"[{MOCHA['overlay0']}]between {esc(top.name)} ({top.agent}) and "
                f"{esc(bot.name)} ({bot.agent})[/]"
            )
        else:
            spread_line = f"[{MOCHA['overlay0']}]spread needs two priced models[/]"
        return (
            f"{self.heading('scale', 'COST PER MILLION OUTPUT TOKENS', 'most expensive first')}\n\n"
            + "\n".join(rows)
            + f"\n\n{spread_line}\n"
            f"[{MOCHA['overlay0']}]{hidden} models below the "
            f"{compact(self.MIN_OUTPUT)}-output floor are omitted as noise[/]"
        )


class CacheLeverage(Panel):
    """How much of the context was served from cache, and how often it was reused."""

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.agents:
            return f"[{MOCHA['overlay0']}]no cache data[/]"

        # Only average reuse over harnesses that actually report cache writes;
        # including the silent ones would inflate the figure.
        reporting = [a for a in m.agents if a.cache_create > 0]
        silent = [a.name for a in m.agents if a.cache_create == 0]
        reads = sum(a.cache_read for a in reporting)
        writes = sum(a.cache_create for a in reporting)
        reuse = reads / writes if writes else 0.0

        name_w = column((a.name for a in m.agents), 8)
        bw = max(10, min(60, self.size.width - 62 - name_w))
        rows = []
        for a in m.agents:
            col = agent_color(a.name)
            filled, empty = self.meter_bar(a.cache_share, bw)
            r = a.reuse
            reuse_cell = (
                f"[b]{r:>7.1f}x[/]" if r is not None else f"[{MOCHA['overlay0']}]{'n/a':>8}[/]"
            )
            if 0 < self.size.width < 105:
                rows.append(
                    f"[{col}]{a.name:<{name_w}}[/] [b]{a.cache_share * 100:5.1f}%[/] cached / reuse {reuse_cell}\n"
                    f"  [{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"{compact(a.cache_read)} read / {compact(a.cache_create)} written"
                )
            else:
                rows.append(
                    f"[{col}]{a.name:<{name_w}}[/] [{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"[b]{a.cache_share * 100:>5.1f}%[/] cached  "
                    f"[{MOCHA['overlay1']}]reuse[/] {reuse_cell}  "
                    f"[{MOCHA['overlay0']}]{compact(a.cache_read):>7} read / "
                    f"{compact(a.cache_create):>6} written[/]"
                )

        note = ""
        if silent:
            note = (
                f"\n[{MOCHA['overlay0']}]{', '.join(silent)} report cache reads but "
                f"never cache writes, so reuse is unmeasurable there - not zero[/]"
            )

        return (
            f"{self.heading('cloud', 'CACHE LEVERAGE', 'input-side accounting')}\n\n"
            f"  [b {MOCHA['teal']}]{m.cache_share * 100:.1f}%[/] "
            f"[{MOCHA['overlay1']}]of every token fed to a model came from cache[/]\n"
            f"  [b {MOCHA['teal']}]{reuse:.1f}x[/] "
            f"[{MOCHA['overlay1']}]average re-reads per token written, across "
            f"{', '.join(a.name for a in reporting) or 'nothing'}[/]\n\n"
            + "\n".join(rows)
            + f"\n\n[{MOCHA['overlay0']}]Cached input is reused context. Pricing varies by model; "
            "this display measures tokens, not dollar savings.[/]" + note
        )


class ThinkingShare(Panel):
    """Reasoning tokens as a share of output. Codex is the only reporter."""

    MIN_OUTPUT = 100_000  # below this a share is one or two sessions of noise

    def render_panel(self) -> str:
        m = self.metrics
        if not m:
            return ""
        if not m.reasoning_total:
            return (
                f"{self.heading('bulb', 'THINKING TOKENS')}\n\n"
                f"  [{MOCHA['overlay0']}]no harness reported reasoning tokens[/]"
            )

        who = ", ".join(sorted(m.reasoning_agents))
        share = m.reasoning_total / m.reasoning_output_total if m.reasoning_output_total else 0.0

        # Sort by the share the bar actually draws. Sorting by raw volume left
        # the bars jumbled, which reads as a rendering fault.
        eligible = [(n, v) for n, v in m.reasoning_by_model.items() if v[1] >= self.MIN_OUTPUT]
        ranked = sorted(eligible, key=lambda kv: -(kv[1][0] / kv[1][1] if kv[1][1] else 0))
        if not ranked:
            return (
                f"{self.heading('bulb', 'THINKING TOKENS', f'reported by {who} only')}\n\n"
                f"  [{MOCHA['overlay0']}]no model cleared the "
                f"{compact(self.MIN_OUTPUT)}-output floor[/]"
            )
        bw = max(10, min(70, self.size.width - 56))
        peak = max((r / o if o else 0) for _, (r, o) in ranked) or 1.0
        rows = []
        for name, (r, out) in ranked:
            frac = r / out if out else 0.0
            filled, empty = self.meter_bar(frac / peak, bw)
            if 0 < self.size.width < 95:
                rows.append(
                    f"[{MOCHA['lavender']}]{esc(name[:28])}[/] [b]{frac * 100:5.1f}%[/]\n"
                    f"  [{MOCHA['lavender']}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"{compact(r)} thinking / {compact(out)} out"
                )
            else:
                rows.append(
                    f"[{MOCHA['lavender']}]{esc(name[:28]):<28}[/] "
                    f"[{MOCHA['lavender']}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                    f"[b]{frac * 100:>5.1f}%[/]  "
                    f"[{MOCHA['overlay0']}]{compact(r):>7} thinking / {compact(out):>7} out[/]"
                )

        return (
            f"{self.heading('bulb', 'THINKING TOKENS', f'reported by {who} only')}\n\n"
            f"  [b {MOCHA['lavender']}]{share * 100:.1f}%[/] "
            f"[{MOCHA['overlay1']}]of output tokens were reasoning, across "
            f"{compact(m.reasoning_output_total)} output[/]\n\n"
            + "\n".join(rows)
            + f"\n\n[{MOCHA['overlay0']}]per-model rows count single-model sessions only - "
            f"a session that switched models cannot be attributed honestly[/]"
        )


class LiveBurn(Panel):
    """The current 5-hour billing window: what it has cost, and where it lands."""

    def render_panel(self) -> str:
        m = self.metrics
        if not m:
            return ""
        b = m.active_block
        if b is None:
            recent = [x for x in m.blocks if not x.is_gap]
            if not recent:
                return (
                    f"{self.heading('gauge', 'LIVE BURN')}\n\n"
                    f"  [{MOCHA['overlay0']}]no billing blocks recorded[/]"
                )
            last = recent[-1]
            return (
                f"{self.heading('gauge', 'LIVE BURN', 'no active block')}\n\n"
                f"  [{MOCHA['overlay1']}]last block closed[/] "
                f"[b]{last.actual_end.strftime('%Y-%m-%d %H:%M')}[/] "
                f"[{MOCHA['overlay0']}]at {money(last.cost)}[/]"
            )

        window = max(1.0, (b.end - b.start).total_seconds() / 3600)
        # Bar and countdown both run from the clock. ccusage's remainingMinutes
        # is frozen at fetch time, and the last message time stops while idle.
        left_h = min(window, max(0.0, (b.end - datetime.now().astimezone()).total_seconds() / 3600))
        remaining_min = int(left_h * 60)
        gw = max(20, min(60, self.size.width - 30))
        filled, empty = self.meter_bar((window - left_h) / window, gw)

        # Projection is the burn rate run to the end of the window, so it only
        # means anything while the rate is non-zero.
        proj = (
            f"[b {MOCHA['red']}]{money(b.proj_cost)}[/] "
            f"[{MOCHA['overlay1']}]by {b.end.strftime('%H:%M')}[/]"
            if b.proj_cost
            else f"[{MOCHA['overlay0']}]idle[/]"
        )

        tc = b.token_counts
        parts = [
            ("output", tc.get("outputTokens", 0), MOCHA["peach"]),
            ("cache write", tc.get("cacheCreationInputTokens", 0), MOCHA["yellow"]),
            ("cache read", tc.get("cacheReadInputTokens", 0), MOCHA["teal"]),
            ("input", tc.get("inputTokens", 0), MOCHA["blue"]),
        ]
        span = sum(v for _, v, _ in parts) or 1
        cw = max(20, min(70, self.size.width - 30))
        # Cache reads are ~97% of the total, so every other segment rounds to
        # zero width. The bar stays honest; the percentages carry the detail.
        comp = "".join(
            f"[{col}]{BAR_FULL * max(0, round(v / span * cw))}[/]" for _, v, col in parts
        )
        legend = "   ".join(
            f"[{col}]{glyph('dot', self.ascii_mode)}[/] "
            f"[{MOCHA['overlay1']}]{name}[/] [b]{compact(v)}[/]"
            f"[{MOCHA['overlay0']}] {v / span * 100:.2g}%[/]"
            for name, v, col in parts
        )

        # Where this block sits against recent ones, so the number has a scale.
        recent = [x for x in m.blocks if not x.is_gap][-30:]
        history = ""
        if len(recent) > 3:
            costs = [x.cost for x in recent]
            spark = sparkline_markup(costs, MOCHA["peach"], self.ascii_mode)
            rank = sum(1 for c in costs if c > b.cost) + 1  # 1 is the costliest
            history = (
                f"\n\n{self.heading('history', 'LAST 30 BLOCKS')}\n\n"
                f"  {spark}\n"
                f"  [{MOCHA['overlay1']}]this block ranks[/] [b]{rank}[/]"
                f"[{MOCHA['overlay0']}]/{len(costs)}[/] "
                f"[{MOCHA['overlay1']}]by spend  ·  median[/] "
                f"[b]{money(sorted(costs)[len(costs) // 2])}[/]"
            )

        return (
            f"{self.heading('gauge', 'LIVE BURN', b.start.strftime('Claude only / opened %H:%M / API estimates'))}\n\n"
            + self.readouts(
                [
                    ("BLOCK API ESTIMATE", money(b.cost)),
                    ("ESTIMATED BURN", f"{money(b.burn_per_hour)}/h"),
                    ("REMAINING", f"{remaining_min} minutes"),
                ]
            )
            + "\n\n"
            + f"  [{MOCHA['peach']}]{filled}[/][{MOCHA['surface1']}]{empty}[/]  "
            f"[b]{remaining_min}m[/] [{MOCHA['overlay1']}]left of "
            f"{window:.0f}h[/]\n\n"
            f"  [{MOCHA['overlay1']}]projected[/] {proj}   "
            f"[{MOCHA['overlay1']}]entries[/] [b]{b.entries}[/]   "
            f"[{MOCHA['overlay1']}]models[/] "
            f"[{MOCHA['overlay0']}]{esc(', '.join(b.models)) or 'none'}[/]\n\n"
            f"{self.heading('chart', 'TOKENS THIS BLOCK', compact(b.tokens) + ' total')}\n\n"
            f"  {comp}\n\n  {legend}" + history
        )


class WorkRhythm(Panel):
    """When the work actually happens: weekday against hour of day.

    Months of daily rows will not fit a terminal, so this folds them into a
    weekday-by-hour punchcard. Each block's cost is spread across the hours between its first
    and last message - never across the whole scheduled window, which would
    invent activity that did not happen.
    """

    DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    def _punchcard(self, m: Metrics) -> list[list[float]]:
        grid = [[0.0] * 24 for _ in range(7)]
        for b in m.blocks:
            if b.is_gap or b.cost <= 0:
                continue
            span = (b.actual_end - b.start).total_seconds()
            if span <= 0:
                grid[b.start.weekday()][b.start.hour] += b.cost
                continue
            cursor = b.start
            while cursor < b.actual_end:
                nxt = min(
                    b.actual_end,
                    (cursor + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0),
                )
                if nxt <= cursor:
                    break
                share = (nxt - cursor).total_seconds() / span
                grid[cursor.weekday()][cursor.hour] += b.cost * share
                cursor = nxt
        return grid

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.blocks:
            return (
                f"{self.heading('history', 'WORK RHYTHM')}\n\n"
                f"  [{MOCHA['overlay0']}]no block data[/]"
            )

        grid = self._punchcard(m)
        flat = [v for row in grid for v in row]
        ramp = heat_ramp()
        cuts = quantile_buckets(flat, len(ramp) - 1)

        cell = max(1, min(5, (self.size.width - 12) // 24))
        scale_y = max(1, min(3, (self.size.height - 13) // 7))
        canvas = Canvas(24 * cell, 7 * scale_y)
        for d in range(7):
            for hr in range(24):
                canvas.fill(
                    hr * cell, d * scale_y, cell, scale_y, ramp[bucket_of(grid[d][hr], cuts)]
                )

        hours = "".join(f"{h:<{cell * 3}}" for h in range(0, 24, 3))
        rows = "\n".join(
            f"[{MOCHA['overlay0']}]{self.DOW[i // scale_y] if i % scale_y == 0 else '   '}[/] {line}"
            for i, line in enumerate(canvas.render().split("\n"))
        )

        by_hour = [sum(grid[d][h] for d in range(7)) for h in range(24)]
        by_dow = [sum(grid[d]) for d in range(7)]
        peak_h = by_hour.index(max(by_hour))
        peak_d = by_dow.index(max(by_dow))

        gaps = [b for b in m.blocks if b.is_gap]
        longest = max(gaps, key=lambda g: g.end - g.start, default=None)
        gap_txt = (
            f"[{MOCHA['overlay1']}]longest quiet spell[/] "
            f"[b]{(longest.end - longest.start).days}d[/] "
            f"[{MOCHA['overlay0']}]from {longest.start.strftime('%b %d')}[/]"
            if longest
            else ""
        )
        real = [b for b in m.blocks if not b.is_gap]
        saturated = sum(1 for b in real if b.active_hours >= 4.5)

        legend = "".join(cell_span("  ", c, None) for c in ramp)
        return (
            f"{self.heading('history', 'WORK RHYTHM', 'Claude blocks / local time / API estimates')}\n\n"
            f"    [{MOCHA['overlay0']}]{hours}[/]\n{rows}\n\n"
            f"[{MOCHA['overlay1']}]less[/] {legend} [{MOCHA['overlay1']}]more[/]   "
            f"[{MOCHA['overlay1']}]busiest[/] [b]{self.DOW[peak_d]}[/] "
            f"[{MOCHA['overlay1']}]and[/] [b]{peak_h:02d}:00[/]   "
            f"[{MOCHA['overlay1']}]blocks[/] [b]{len(real)}[/] "
            f"[{MOCHA['overlay0']}]({saturated} ran the full 5h)[/]   {gap_txt}\n"
            f"[{MOCHA['overlay0']}]cost is spread across each block's first-to-last "
            f"message, not its whole scheduled window[/]"
        )


class ModelRiver(Panel):
    """Share of daily spend by model - which models displaced which, and when."""

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.day_model:
            return (
                f"{self.heading('chart', 'MODEL MIGRATION')}\n\n"
                f"  [{MOCHA['overlay0']}]no per-model daily data[/]"
            )

        height = max(6, min(self.size.height - 13, 28))
        width = max(20, self.size.width - 8)
        days = sorted(m.day_model)[-width:]

        # Rank models globally so a colour means the same thing in every column.
        totals: dict[str, float] = {}
        for d in days:
            for name, c in m.day_model[d].items():
                totals[name] = totals.get(name, 0.0) + c
        top = [n for n, _ in sorted(totals.items(), key=lambda kv: -kv[1])][
            : len(MODEL_PALETTE) - 1
        ]
        colors = {n: MODEL_PALETTE[i] for i, n in enumerate(top)}
        other = MODEL_PALETTE[-1]

        canvas = Canvas(width, height)
        for col, d in enumerate(days):
            spend = m.day_model[d]
            day_total = sum(spend.values())
            if day_total <= 0:
                continue
            ordered = [(n, spend.get(n, 0.0)) for n in top if spend.get(n, 0.0) > 0]
            rest = day_total - sum(v for _, v in ordered)
            if rest > 0:
                ordered.append(("other", rest))
            # Largest-remainder so the column always fills exactly `height`.
            exact = [(n, v / day_total * height) for n, v in ordered]
            rows = [(n, int(e)) for n, e in exact]
            short = height - sum(r for _, r in rows)
            for i in sorted(range(len(exact)), key=lambda i: -(exact[i][1] - int(exact[i][1])))[
                :short
            ]:
                rows[i] = (rows[i][0], rows[i][1] + 1)
            y = height
            for name, n in rows:
                if n <= 0:
                    continue
                y -= n
                x0 = col * width // len(days)
                x1 = (col + 1) * width // len(days)
                canvas.fill(x0, y, max(1, x1 - x0), n, colors.get(name, other))

        # "[pi] gpt-5.6-sol" and "gpt-5.6-sol" are different harnesses running the
        # same model. Stripping the prefix outright produced two legend entries
        # with identical text, so keep the harness as a short marker.
        legend_items = [
            f"[{colors[n]}]{glyph('dot', self.ascii_mode)}[/] "
            f"[{MOCHA['overlay1']}]{esc(short_model(n))}[/]"
            for n in top[:8]
        ]
        span = f"{days[0]} → {days[-1]}" if days else ""
        return (
            f"{self.heading('chart', 'MODEL MIGRATION', f'share of daily spend, {span}')}\n\n"
            f"[{MOCHA['overlay0']}]100%[/]\n{canvas.render()}\n"
            f"[{MOCHA['overlay0']}]0%   {days[0]}{' · '}{days[-1]}[/]\n\n"
            + "   ".join(legend_items)
            + f"\n[{MOCHA['overlay0']}]each column is one day normalised to full "
            f"height - this shows share, not volume[/]"
        )


class _AgentTotals:
    """Adapts an AgentStat to the field names the totals table reads."""

    def __init__(self, a: AgentStat) -> None:
        self.input_tokens = a.input_tokens
        self.output_tokens = a.output_tokens
        self.cache_read = a.cache_read
        self.cache_create = a.cache_create
        self.total_tokens = a.tokens
        self.cost = a.cost
        self.agent = a.name


class TotalsTable(Panel):
    """Token totals per harness and per model - the full ledger, aligned.

    Sorted by total tokens rather than cost, because a cheap model can still
    dominate volume and that is the thing this view is for.
    """

    MODEL_W = 24  # model names are clipped to fit this column

    # Same columns ccusage's own tables use, in the same order.
    COLS = [
        ("input", "input_tokens"),
        ("output", "output_tokens"),
        ("cache create", "cache_create"),
        ("cache read", "cache_read"),
    ]

    def _table(
        self, rows: Sequence[tuple[str, str, Any]], bar_w: int, name_w: int, tag_w: int
    ) -> str:
        """rows: (display name, colour, stat object carrying the token fields)."""
        if 0 < self.size.width < 130:
            lines = []
            for name, col, st in rows:
                tag = f" / {st.agent}" if tag_w else ""
                label = (name + tag)[: max(16, self.content_size.width - 16)]
                lines += [
                    f"[{col}]{esc(label)}[/] [b]{compact(st.total_tokens)} tok[/]",
                    f"  input {compact(st.input_tokens):>9}   output {compact(st.output_tokens):>9}",
                    f"  cache create {compact(st.cache_create):>8}   read {compact(st.cache_read):>8}",
                    f"  API estimate {money(st.cost)}",
                    "",
                ]
            lines.append(
                f"[b]TOTAL {compact(sum(r[2].total_tokens for r in rows))} tokens / "
                f"{money(sum(r[2].cost for r in rows))} API est.[/]"
            )
            return "\n".join(lines)
        peak = max((r[2].total_tokens for r in rows), default=1) or 1
        grand = sum(r[2].total_tokens for r in rows) or 1

        # Data rows are bar + one space + name + tag; the header pad must match
        # exactly or every column label sits one cell off its numbers.
        lead = bar_w + 1 + name_w + tag_w
        header = (
            f"{' ' * lead}"
            + "".join(f"[{MOCHA['overlay0']}]{label:>13}[/]" for label, _ in self.COLS)
            + f"[{MOCHA['overlay0']}]{'total tokens':>14}[/]"
            + f"[{MOCHA['overlay0']}]{'cost (USD)':>12}[/]"
            + f"[{MOCHA['overlay0']}]{'share':>8}[/]"
        )
        rule = f"[{MOCHA['surface1']}]{'─' * (lead + 13 * len(self.COLS) + 34)}[/]"

        lines = [header, rule]
        for name, col, st in rows:
            filled, empty = self.meter_bar(st.total_tokens / peak, bar_w)
            tag = ""
            if tag_w:
                agent = getattr(st, "agent", "")
                tag = f"[{MOCHA['overlay0']}]{agent[: tag_w - 1]:<{tag_w}}[/]"
            cells = "".join(
                f"[{MOCHA['subtext0']}]{compact(getattr(st, attr, 0)):>13}[/]"
                for _, attr in self.COLS
            )
            lines.append(
                f"[{col}]{filled}[/][{MOCHA['surface1']}]{empty}[/] "
                f"[{col}]{esc(name[: name_w - 1]):<{name_w}}[/]{tag}"
                f"{cells}"
                f"[b]{compact(st.total_tokens):>14}[/]"
                f"[{MOCHA['overlay1']}]{money(st.cost):>12}[/]"
                f"[{MOCHA['overlay0']}]{st.total_tokens / grand * 100:>7.1f}%[/]"
            )
        lines.append(rule)
        lines.append(
            f"{' ' * (lead - name_w - tag_w)}"
            f"[b]{'TOTAL':<{name_w}}[/]{' ' * tag_w}"
            + "".join(
                f"[b {MOCHA['subtext1']}]"
                f"{compact(sum(getattr(r[2], attr, 0) for r in rows)):>13}[/]"
                for _, attr in self.COLS
            )
            + f"[b]{compact(grand):>14}[/]"
            + f"[b {MOCHA['peach']}]{money(sum(r[2].cost for r in rows)):>12}[/]"
            + f"[{MOCHA['overlay0']}]{'100.0%':>8}[/]"
        )
        return "\n".join(lines)

    def render_panel(self) -> str:
        m = self.metrics
        if not m or not m.agents:
            return f"[{MOCHA['overlay0']}]no totals yet[/]"

        # Everything but the bar has a fixed width; the bar takes what is left.
        harness_w = column((a.name for a in m.agents), 7) + 1
        fixed = 1 + self.MODEL_W + harness_w + 13 * len(self.COLS) + 34
        bar_w = max(6, min(14, (self.size.width or 140) - fixed))

        harness_rows = [
            (a.name, agent_color(a.name), _AgentTotals(a))
            for a in sorted(m.agents, key=lambda a: -a.tokens)
        ]
        model_rows = [
            (short_model(ms.name), agent_color(ms.agent), ms)
            for ms in sorted(m.models, key=lambda ms: -ms.total_tokens)
            if ms.total_tokens > 0
        ]

        # `input` is the API's own field: tokens neither read from cache nor
        # written to it. The three are disjoint, so at a 97% hit rate input
        # looks implausibly small. Unlabelled, it reads as "context sent".
        notes = [
            "the input column counts uncached tokens only - the two cache "
            "columns are the rest of what was actually sent to the model"
        ]
        if m.unpriced_models:
            notes.append("unpriced models (estimate incomplete): " + ", ".join(m.unpriced_models))
        if m.harness_priced_models:
            notes.append(
                "no ccusage rate, cost is the harness's own logged figure: "
                + ", ".join(m.harness_priced_models)
            )
        # ccusage occasionally reports harness usage that no model breakdown
        # accounts for. It is tiny, but the two TOTAL rows would differ with no
        # explanation, so say so rather than let it look like a bug here.
        unattributed = m.total_tokens - sum(ms.total_tokens for ms in m.models)
        if unattributed:
            notes.append(
                f"{compact(abs(unattributed))} tokens "
                f"({abs(unattributed) / (m.total_tokens or 1) * 100:.6f}%) separate upstream declared totals "
                f"from summed model token fields; both source values are preserved"
            )
        tail = "\n" + "\n".join(f"[{MOCHA['overlay0']}]{esc(n)}[/]" for n in notes) if notes else ""

        return (
            f"{self.heading('scale', 'TOKENS BY HARNESS')}\n\n"
            + self._table(harness_rows, bar_w, harness_w, 0)
            + f"\n\n{self.heading('chart', 'TOKENS BY MODEL', 'sorted by volume / API estimates')}\n\n"
            + self._table(model_rows, bar_w, self.MODEL_W, harness_w)
            + tail
        )


class Ticker(Panel):
    """Live feed of assistant turns landing across every harness at once.

    This is the one view that does not go through ccusage: ccusage aggregates,
    and a ticker needs individual events the moment they hit disk.
    """

    MAX_ROWS = 400
    FRESH_SECONDS = 4.0  # how long a new row stays highlighted

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.events: deque[TickEvent] = deque(maxlen=self.MAX_ROWS)
        self.quota: dict[str, float] = {}
        self.started = time.time()
        self.polls = 0
        self.pulse_ids: set = set()

    def add(self, events: list[TickEvent], quota: dict[str, float], initial: bool = False) -> None:
        self.polls += 1
        self.quota.update(quota)
        self.pulse_ids = set() if initial else {e.event_id or id(e) for e in events}
        if events:
            self.events.extend(events)
        self.refresh()

    def render_panel(self) -> str:
        now = time.time()
        window = [e for e in self.events if 0 <= now - e.when.timestamp() < 300]
        count, output = len(window), sum(e.output for e in window)
        if self.is_mounted:
            app = cast("Bonfire", self.app)
            count = app.activity.turns(now)
            output = app.activity.recent_output(now)
        name_w = column((e.harness for e in self.events), 9)
        lines = [
            self.heading("spark", "LIVE TICKER", "recorded response events"),
            "",
            f"[b]{count}[/] responses / 5 min   [b]{compact(output)}[/] output tokens",
            f"[{MOCHA['overlay0']}]{'Time':<11}{'Harness':<{name_w + 1}}"
            "Model / output / input-side usage[/]",
            "",
        ]
        if not self.events:
            lines.append(
                f"[{MOCHA['overlay0']}]Observing session logs; no responses in view yet.[/]"
            )
        width = self.content_size.width or 130
        for e in sorted(self.events, key=lambda e: e.when, reverse=True):
            col = agent_color(e.harness)
            fresh = (
                (e.event_id or id(e)) in self.pulse_ids
                and 0 <= now - e.when.timestamp() <= self.FRESH_SECONDS
                and (not self.is_mounted or getattr(self.app, "motion_mode", "off") != "off")
            )
            dot = ">" if fresh else " "
            model = short_model(e.model)
            if width < 100:
                lines.append(
                    f"[{MOCHA['overlay0']}]{e.when:%H:%M:%S}[/] [{col}]{dot} {esc(e.harness)}[/] "
                    f"[b]{compact(e.output)} out[/]"
                )
                lines.append(f"  {esc(model[: max(12, width - 4)])}")
                lines.append(
                    f"  input {compact(e.input)} + cache {compact(e.cache_read + e.cache_write)} "
                    f"/ {compact(e.total)} total"
                )
                lines.append("")
            else:
                model_w = max(16, min(30, width - 71 - name_w))
                lines.append(
                    f"[{MOCHA['overlay0']}]{e.when:%H:%M:%S}[/] [{col}]{dot} {e.harness:<{name_w}}[/] "
                    f"{esc(model[:model_w]):<{model_w}} "
                    f"[b]{compact(e.output):>7} out[/]  "
                    f"[{MOCHA['overlay0']}]{compact(e.input):>7} input  "
                    f"{compact(e.cache_read):>7} cached  {compact(e.thinking):>6} think[/] "
                    f"[b]{compact(e.total):>8} total[/]"
                )
        return "\n".join(lines)


PANELS: dict[str, type[Panel]] = {
    "burn": LiveBurn,
    "ticker": Ticker,
    "totals": TotalsTable,
    "heatmap": CalendarHeatmap,
    "race": HarnessRace,
    "cache": CacheLeverage,
    "efficiency": EfficiencyBoard,
    "rhythm": WorkRhythm,
    "river": ModelRiver,
    "thinking": ThinkingShare,
}
