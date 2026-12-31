"""Bounded, clock-injected accounting for recorded response activity.

The chart uses sixty five-second buckets; numeric windows are exactly
``(now - window, now]``, including fractional-second boundaries. These are
recorded output tokens, not measured streaming speed. Up to two seconds of
future clock skew is retained but excluded until its timestamp is due; more
distant future events are rejected. Neither kind produces an arrival pulse.

The caller must mark startup backfill with ``initial=True``. Backfill can add
useful chart data, but cannot prove full coverage of a bounded file tail.
Coverage becomes complete after five minutes of continuous observation.
"""

from __future__ import annotations

import heapq
import math
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _Point:
    output: int
    turns: int
    model: str


@dataclass
class _Bucket:
    output: int = 0
    turns: int = 0
    points: dict[float, _Point] = field(default_factory=dict)


@dataclass
class _Harness:
    model: str = "?"
    last_at: float = float("-inf")
    buckets: dict[int, _Bucket] = field(default_factory=dict)


class ActivityStore:
    """In-memory activity only; never reads files or performs UI work.

    Exact timestamps are aggregated inside one-second buckets. Capacity is
    independent of the response feed: 128 harnesses, 65,536 timestamp points,
    and 65,536 source identities. Capacity loss is explicitly reported as
    incomplete coverage. Distinct events without identities are never merged
    by token-value equality. Calls should use a nondecreasing wall clock.
    """

    RETENTION = 360
    MAX_HARNESSES = 128
    MAX_POINTS: int = 65_536
    MAX_IDENTITIES: int = 65_536
    FUTURE_TOLERANCE = 2.0
    PULSE_WINDOW = 5.0

    def __init__(self, started_at: float | None = None) -> None:
        self.coverage_start = time.time() if started_at is None else float(started_at)
        self.last_arrival = 0.0
        self.dropped_events = 0
        self.rejected_future = 0
        self.invalid_events = 0
        self._now = self.coverage_start
        self._data: dict[str, _Harness] = {}
        self._order: list[tuple[float, str]] = []
        self._future: list[tuple[float, str]] = []
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._points = 0
        self._pruned_second: int | None = None
        self._truncated_until = float("-inf")

    @property
    def harnesses(self) -> list[str]:
        return sorted(self._data)

    @property
    def truncated(self) -> bool:
        return self._now < self._truncated_until

    @property
    def history_complete(self) -> bool:
        return self._now - self.coverage_start >= 300 and not self.truncated

    def coverage_label(self, now: float) -> str:
        self._advance(now)
        if self.truncated:
            return "partial history - capacity limit"
        if self.history_complete:
            return "5 min observed"
        observed = max(0, min(300, int(now - self.coverage_start)))
        return f"partial history - {observed}s observed"

    def _limit(self, when: float, now: float) -> None:
        self.dropped_events += 1
        self._truncated_until = max(self._truncated_until, min(when, now) + 300)

    def _latest(self, harness: str, when: float, model: str) -> None:
        data = self._data[harness]
        if when >= data.last_at:
            data.last_at, data.model = when, model

    def _remove(self, when: float, harness: str) -> bool:
        buckets = self._data[harness].buckets
        second = math.floor(when)
        bucket = buckets.get(second)
        if bucket is None:
            return False
        point = bucket.points.pop(when, None)
        if point is None:
            return False
        bucket.output -= point.output
        bucket.turns -= point.turns
        self._points -= 1
        if not bucket.points:
            del buckets[second]
        return True

    def _advance(self, now: float) -> None:
        self._now = float(now)
        cutoff = now - self.RETENTION
        while self._order and self._order[0][0] <= cutoff:
            self._remove(*heapq.heappop(self._order))
        while self._future and self._future[0][0] <= now:
            when, harness = heapq.heappop(self._future)
            bucket = self._data[harness].buckets.get(math.floor(when))
            point = bucket.points.get(when) if bucket else None
            if point is not None:
                self._latest(harness, when, point.model)
        # Identity expiry handles out-of-order ingestion, not just queue heads.
        if self._pruned_second != math.floor(now):
            self._pruned_second = math.floor(now)
            for key, when in list(self._seen.items()):
                if when <= cutoff:
                    del self._seen[key]

    def ingest(self, events: Iterable[Any], now: float, initial: bool = False) -> list[Any]:
        """Return only fresh arrivals suitable for decorative pulses.

        ``event_id`` is an optional stable source identity. Replayed identities
        do not count twice; equal-valued turns with different IDs do count.
        Late arrivals stay in their original timestamp bucket.
        """
        self._advance(now)
        arrivals: list[Any] = []
        for event in events:
            try:
                when = float(event.when.timestamp())
                harness = str(event.harness)
                model = str(event.model)
                output = event.output
                if not math.isfinite(when) or not isinstance(output, int) or output < 0:
                    raise ValueError("invalid output count or timestamp")
            except (AttributeError, TypeError, ValueError, OverflowError):
                self.invalid_events += 1
                continue
            if when > now + self.FUTURE_TOLERANCE:
                self.rejected_future += 1
                continue
            if harness not in self._data:
                if len(self._data) >= self.MAX_HARNESSES:
                    self._limit(when, now)
                    continue
                self._data[harness] = _Harness()
            if when <= now - self.RETENTION:
                self._latest(harness, when, model)
                continue
            identity = getattr(event, "event_id", None)
            if identity:
                key = (harness, str(identity))
                if key in self._seen:
                    continue
                if len(self._seen) >= self.MAX_IDENTITIES:
                    _, lost_at = self._seen.popitem(last=False)
                    self._limit(lost_at, now)
                self._seen[key] = when
            if when <= now:
                self._latest(harness, when, model)
            buckets = self._data[harness].buckets
            second = math.floor(when)
            bucket = buckets.get(second)
            point = bucket.points.get(when) if bucket else None
            if point is None:
                if self._points >= self.MAX_POINTS:
                    lost_at, lost_harness = heapq.heappop(self._order)
                    self._remove(lost_at, lost_harness)
                    self._limit(lost_at, now)
                bucket = buckets.setdefault(second, _Bucket())
                point = bucket.points[when] = _Point(0, 0, model)
                self._points += 1
                heapq.heappush(self._order, (when, harness))
                if when > now:
                    heapq.heappush(self._future, (when, harness))
            point.output += output
            point.turns += 1
            point.model = model
            assert bucket is not None
            bucket.output += output
            bucket.turns += 1
            if not initial and 0 <= now - when <= self.PULSE_WINDOW:
                arrivals.append(event)
                self.last_arrival = now
        # Repeated future-capacity eviction cannot leave an unbounded heap.
        if len(self._future) > self.MAX_POINTS:
            self._future = [(t, h) for t, h in self._order if t > now]
            heapq.heapify(self._future)
        return arrivals

    def series(self, harness: str, now: float) -> list[float]:
        """Sixty five-second bins, including the current partial bin.

        Returned values remain Python integers to preserve exact token counts;
        renderers may interpolate separate display values as floats.
        """
        self._advance(now)
        result: list[float] = [0] * 60
        first = math.floor(now / 5) - 59
        data = self._data.get(harness)
        if data:
            for second, bucket in data.buckets.items():
                index = second // 5 - first
                if 0 <= index < 60 and second <= now:
                    result[index] += (
                        bucket.output
                        if second + 1 <= now
                        else sum(p.output for t, p in bucket.points.items() if t <= now)
                    )
        return result

    def _window(self, now: float, seconds: int, harness: str | None, field_name: str) -> int:
        self._advance(now)
        lower = now - seconds
        if harness is None:
            selected = self._data.values()
        else:
            selected = [self._data[harness]] if harness in self._data else []
        total = 0
        for data in selected:
            for second, bucket in data.buckets.items():
                if second + 1 <= lower or second > now:
                    continue
                if lower < second and second + 1 <= now:
                    total += getattr(bucket, field_name)
                else:
                    total += sum(
                        getattr(p, field_name) for t, p in bucket.points.items() if lower < t <= now
                    )
        return total

    def output_rate(self, now: float, harness: str | None = None) -> int:
        return self._window(now, 60, harness, "output")

    def recent_output(self, now: float, harness: str | None = None) -> int:
        return self._window(now, 300, harness, "output")

    def turns(self, now: float, harness: str | None = None, seconds: int = 300) -> int:
        return self._window(now, seconds, harness, "turns")

    def roster(self, now: float) -> list[dict[str, Any]]:
        self._advance(now)
        rows = []
        for harness in self.harnesses:
            data = self._data[harness]
            rows.append(
                {
                    "harness": harness,
                    "model": data.model,
                    "last_at": data.last_at if math.isfinite(data.last_at) else None,
                    "output_60s": self.output_rate(now, harness),
                    "output_300s": self.recent_output(now, harness),
                    "turns_300s": self.turns(now, harness),
                }
            )
        return rows


class SharedActivity:
    """Read-only view of the collector's authoritative counters.

    It answers the same questions as ActivityStore from one collector payload,
    so widgets never care which of the two they were given.
    """

    def __init__(self, live: dict[str, Any], harness: str | None = None):
        self.live = live
        self.selected = harness
        self.coverage_start = live.get("coverage_start", 0.0)
        self.truncated = live.get("truncated", False)

    @property
    def harnesses(self) -> list[str]:
        return [r["harness"] for r in self.roster(0)]

    def roster(self, now: float) -> list[dict[str, Any]]:
        return [
            r
            for r in self.live.get("roster", [])
            if not self.selected or r["harness"] == self.selected
        ]

    def series(self, harness: str, now: float) -> list[float]:
        return self.live.get("series", {}).get(harness, [0] * 60)

    def _total(self, field: str, harness: str | None) -> int:
        return sum(
            r.get(field, 0) for r in self.roster(0) if harness is None or r["harness"] == harness
        )

    def output_rate(self, now: float, harness: str | None = None) -> int:
        return self._total("output_60s", harness)

    def recent_output(self, now: float, harness: str | None = None) -> int:
        return self._total("output_300s", harness)

    def turns(self, now: float, harness: str | None = None) -> int:
        return self._total("turns_300s", harness)

    def coverage_label(self, now: float) -> str:
        return self.live.get("coverage", "waiting for collector")

    def ingest(self, events, now: float, initial: bool = False):
        # Events animate arrivals; counters always come from the collector.
        return [] if initial else [e for e in events if 0 <= now - e.when.timestamp() <= 5]
