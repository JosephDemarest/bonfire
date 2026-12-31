"""Synthetic usage for ``bonfire --demo``, the screenshots and the test suite.

Every number here is invented. The snapshot is shaped exactly like ccusage's
JSON and reconciles the same way (rows are the sum of their agents, totals the
sum of the rows), and the live events run through the real collector, so the
demo exercises the shipped code paths without reading a log or starting a
process.
"""

from __future__ import annotations

import itertools
import math
import random
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from bonfire.collector import AGGREGATE_INTERVAL, Collector
from bonfire.snapshot import ROW_FIELDS, Snapshot
from bonfire.tailer import TickEvent

HISTORY_DAYS = 120
WEEKDAY_LOAD = (1.0, 1.1, 1.15, 1.05, 0.9, 0.35, 0.25)


@dataclass(frozen=True)
class Profile:
    """One model under one harness, with made-up but plausible economics."""

    harness: str
    model: str
    output: int  # typical output tokens on a full weekday
    context: int  # cached tokens read per output token
    rates: tuple[float, float, float, float]  # illustrative USD/M: in, out, write, read
    first: float = 0.0  # when it enters and leaves the history, 0..1
    last: float = 1.0
    writes: bool = False  # whether the harness reports cache writes
    reasoning: float = 0.0  # share of output that is reasoning, where reported


PROFILES = (
    Profile("claude", "claude-opus-5", 150_000, 150, (5, 25, 6.25, 0.5), 0.0, 0.55, True),
    Profile("claude", "claude-opus-5-5", 170_000, 140, (5, 25, 6.25, 0.5), 0.45, 1.0, True),
    Profile("claude", "claude-sonnet-5-5", 210_000, 120, (2, 10, 2.5, 0.1), 0.3, 1.0, True),
    Profile("claude", "claude-haiku-5-5", 60_000, 60, (0.1, 0.5, 0.125, 0.01), 0.2, 1.0, True),
    Profile("codex", "gpt-5.6-sol", 130_000, 95, (4, 20, 0, 0.4), 0.0, 0.6, reasoning=0.44),
    Profile("codex", "gpt-6-astra", 90_000, 110, (6, 30, 0, 0.6), 0.35, 1.0, reasoning=0.61),
    Profile("codex", "gpt-6.1-sol", 150_000, 90, (2, 10, 0, 0.1), 0.65, 1.0, reasoning=0.38),
    Profile("antigravity", "gemini-3.8-flash-high", 80_000, 45, (0.5, 3, 0, 0.05), 0.5),
    Profile("omp", "[omp] gpt-5.6-sol", 26_000, 240, (4, 20, 4, 0.4), 0.1, 0.8, True),
    Profile("omp", "[omp] deepseek-v4-flash", 70_000, 70, (0.3, 1.2, 0.3, 0.03), 0.4, 1.0, True),
    Profile("ompx", "[ompx] gpt-5.6-sol", 48_000, 100, (4, 20, 0, 0.4), 0.15),
    Profile("hermes", "qwen3-coder", 22_000, 30, (0.4, 1.6, 0, 0.04), 0.25),
)

TOKEN_FIELDS = ("inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens")


def _breakdown(profile: Profile, output: int, rng: random.Random) -> dict[str, Any]:
    tokens = (
        int(output * rng.uniform(0.08, 0.3)),
        output,
        int(output * rng.uniform(4, 8)) if profile.writes else 0,
        int(output * profile.context * rng.uniform(0.8, 1.2)),
    )
    cost = sum(n * rate for n, rate in zip(tokens, profile.rates, strict=True)) / 1e6
    return {
        "modelName": profile.model,
        "cost": cost,
        **dict(zip(TOKEN_FIELDS, tokens, strict=True)),
    }


def _row(parts: Iterable[dict[str, Any]], cost_key: str) -> dict[str, Any]:
    parts = list(parts)
    row: dict[str, Any] = {name: sum(p[name] for p in parts) for name in TOKEN_FIELDS}
    row["totalTokens"] = sum(row[name] for name in TOKEN_FIELDS)
    row["totalCost"] = sum(p[cost_key] for p in parts)
    return row


def _day(day: date, position: float, rng: random.Random) -> list[dict[str, Any]]:
    """The agent rows of one day; empty on a day off."""
    if day.weekday() >= 5 and rng.random() < 0.3:
        return []
    load = WEEKDAY_LOAD[day.weekday()] * rng.lognormvariate(0, 0.35) * (0.6 + 0.7 * position)
    models: dict[str, list[dict[str, Any]]] = {}
    for profile in PROFILES:
        if not profile.first <= position <= profile.last:
            continue
        # A model ramps in over about two weeks and fades out the same way.
        ramp = min(1.0, (position - profile.first) * 8 + 0.15, (profile.last - position) * 8 + 0.4)
        output = int(profile.output * load * ramp * rng.lognormvariate(0, 0.3))
        if output > 500:
            models.setdefault(profile.harness, []).append(_breakdown(profile, output, rng))
    return [
        {
            "agent": harness,
            **_row(rows, "cost"),
            "modelsUsed": [r["modelName"] for r in rows],
            "modelBreakdowns": rows,
        }
        for harness, rows in models.items()
    ]


def _sessions(period: str, agents: list[dict[str, Any]], rng: random.Random) -> list[dict]:
    """Sessions for one day. Codex alone reports reasoning, as in the real data."""
    reasoning = {p.model: p.reasoning for p in PROFILES if p.reasoning}
    out = []
    for agent in agents:
        rows = agent["modelBreakdowns"]
        # Now and then one session switched models and cannot be attributed.
        groups = [rows] if len(rows) > 1 and rng.random() < 0.2 else [[r] for r in rows]
        for index, group in enumerate(groups):
            output = sum(r["outputTokens"] for r in group)
            thought = sum(int(r["outputTokens"] * reasoning.get(r["modelName"], 0)) for r in group)
            out.append(
                {
                    "agent": agent["agent"],
                    "period": f"demo-{period}-{agent['agent']}-{index}",
                    "modelsUsed": [r["modelName"] for r in group],
                    "outputTokens": output,
                    "metadata": {"reasoningOutputTokens": thought} if thought else {},
                }
            )
    return out


def _block(start: datetime, minutes: float, claude: dict[str, Any], share: float) -> dict[str, Any]:
    counts = {
        "inputTokens": int(claude["inputTokens"] * share),
        "outputTokens": int(claude["outputTokens"] * share),
        "cacheCreationInputTokens": int(claude["cacheCreationTokens"] * share),
        "cacheReadInputTokens": int(claude["cacheReadTokens"] * share),
    }
    return {
        "startTime": start.isoformat(),
        "endTime": (start + timedelta(hours=5)).isoformat(),
        "actualEndTime": (start + timedelta(minutes=minutes)).isoformat(),
        "costUSD": claude["totalCost"] * share,
        "totalTokens": sum(counts.values()),
        "entries": max(3, counts["outputTokens"] // 600),
        "models": claude["modelsUsed"],
        "isActive": False,
        "isGap": False,
        "tokenCounts": counts,
    }


def _blocks(daily: list[dict], now: datetime, rng: random.Random) -> list[dict[str, Any]]:
    """Claude's five-hour windows, the gaps between them, and one active now."""
    out: list[dict[str, Any]] = []
    active_start = (now - timedelta(hours=2, minutes=10)).replace(minute=0, second=0, microsecond=0)
    for row in daily[:-1]:
        claude = next((a for a in row["agents"] if a["agent"] == "claude"), None)
        if claude is None:
            continue
        midnight = datetime.fromisoformat(row["period"]).astimezone()
        starts = [9, 14, 20][: rng.choice((1, 2, 2, 3))]
        weights = [rng.uniform(0.5, 1.5) for _ in starts]
        for hour, weight in zip(starts, weights, strict=True):
            start = midnight + timedelta(hours=hour + rng.choice((0, 0, 1)))
            if start + timedelta(hours=5) > active_start:
                continue
            minutes = rng.uniform(70, 295) if hour < 20 else rng.uniform(40, 180)
            out.append(_block(start, minutes, claude, weight / sum(weights)))

    today = next((a for a in daily[-1]["agents"] if a["agent"] == "claude"), None)
    if today is not None:
        elapsed = (now - active_start).total_seconds() / 60 - 1
        block = _block(active_start, elapsed, today, 1.0)
        rate = block["costUSD"] / elapsed
        remaining = int(300 - elapsed)
        block |= {
            "isActive": True,
            "burnRate": {
                "costPerHour": rate * 60,
                "tokensPerMinute": block["totalTokens"] / elapsed,
            },
            "projection": {
                "totalCost": block["costUSD"] + rate * remaining,
                "totalTokens": int(block["totalTokens"] * 300 / elapsed),
                "remainingMinutes": remaining,
            },
        }
        out.append(block)

    gaps = []
    for before, after in itertools.pairwise(out):
        if before["endTime"] < after["startTime"]:
            gaps.append(
                {
                    "startTime": before["endTime"],
                    "endTime": after["startTime"],
                    "isGap": True,
                    "costUSD": 0.0,
                    "totalTokens": 0,
                }
            )
    return sorted(out + gaps, key=lambda b: b["startTime"])


def demo_snapshot(seed: int = 7) -> Snapshot:
    """Four months of invented history ending today."""
    rng = random.Random(seed)
    now = datetime.now().astimezone()
    daily: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    for offset in range(HISTORY_DAYS):
        day = now.date() - timedelta(days=HISTORY_DAYS - 1 - offset)
        agents = _day(day, offset / (HISTORY_DAYS - 1), rng)
        if not agents and offset == HISTORY_DAYS - 1:
            # Always have something to show for today, weekend or not.
            agents = _day(day - timedelta(days=3), 1.0, rng)
        if not agents:
            continue  # ccusage emits no row for a day without usage
        row = {"agent": "all", "period": day.isoformat(), "agents": agents}
        row |= {name: sum(a[name] for a in agents) for name in ROW_FIELDS}
        daily.append(row)
        sessions += _sessions(row["period"], agents, rng)
    totals = {name: sum(row[name] for row in daily) for name in ROW_FIELDS}
    stamp = time.time()
    return Snapshot(
        sections={"daily": daily, "session": sessions, "totals": totals},
        blocks={"blocks": _blocks(daily, now, rng)},
        fetched_at=stamp,
        sections_at=stamp,
        blocks_at=stamp,
    )


class DemoTailer:
    """Invented responses, a pure function of the clock and the seed.

    Implements the part of Tailer the collector uses. The first poll backfills
    five minutes so the chart opens with a full window.
    """

    # harness, model, chance of a response per second, median output tokens
    LIVE = (
        ("claude", "claude-opus-5-5", 0.13, 420),
        ("claude", "claude-sonnet-5-5", 0.10, 300),
        ("codex", "gpt-6.1-sol", 0.12, 360),
        ("codex", "gpt-6-astra", 0.05, 650),
        ("antigravity", "gemini-3.8-flash-high", 0.06, 260),
        ("omp", "deepseek-v4-flash", 0.05, 240),
    )
    BACKFILL = 300

    def __init__(self, seed: int = 7) -> None:
        self.seed = seed
        self.primed = False
        self.live_warning = ""
        self.quota = {"codex": 42.5}
        self._next_second = 0

    def _second(self, second: int) -> list[TickEvent]:
        events = []
        for index, (harness, model, chance, median) in enumerate(self.LIVE):
            rng = random.Random(f"{self.seed}:{second}:{index}")
            # Agents work in bursts; a slow wave per model gives the chart shape.
            wave = 0.55 + 0.45 * math.sin(second / (23 + 9 * index) + index * 1.7)
            if rng.random() > chance * 2 * wave:
                continue
            output = max(20, int(median * rng.lognormvariate(0, 0.8)))
            events.append(
                TickEvent(
                    when=datetime.fromtimestamp(second + rng.random()).astimezone(),
                    harness=harness,
                    model=model,
                    input=rng.randrange(20, 2_500),
                    output=output,
                    cache_read=rng.randrange(18_000, 160_000),
                    cache_write=rng.randrange(300, 9_000) if harness in ("claude", "omp") else 0,
                    thinking=int(output * rng.uniform(0.2, 0.7)) if harness != "omp" else 0,
                    seen_at=second + 1.0,
                    event_id=f"demo:{index}:{second}",
                )
            )
        return events

    def poll(self) -> list[TickEvent]:
        now = math.floor(time.time())
        start = self._next_second if self.primed else now - self.BACKFILL
        self.primed = True
        self._next_second = now
        events = [event for second in range(start, now) for event in self._second(second)]
        return sorted(events, key=lambda event: event.when)


class DemoClient:
    """Stands in for CollectorClient by stepping a private, in-process collector."""

    def __init__(self, seed: int = 7) -> None:
        self._lock = threading.Lock()
        self._collector = Collector(
            tailer=DemoTailer(seed),
            fetcher=lambda _previous: demo_snapshot(seed),
            loader=lambda: demo_snapshot(seed),
        )
        # The invented history covers the whole chart, so nothing is unknown.
        self._collector.activity.coverage_start -= DemoTailer.BACKFILL
        # The loader already produced a current snapshot; do not refetch at once.
        self._collector.next_aggregate = time.time() + AGGREGATE_INTERVAL

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._collector.step()
            return self._collector.snapshot()

    def refresh(self) -> dict[str, Any]:
        return {"queued": self._collector.refresh()}

    def close(self) -> None:
        self._collector.stop.set()
