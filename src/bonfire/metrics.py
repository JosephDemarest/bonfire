"""Everything the views show, derived once per snapshot from ccusage's JSON."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from bonfire.formatting import parse_time
from bonfire.snapshot import Snapshot

AGENT_ORDER = ["claude", "codex", "antigravity", "omp", "ompx", "pi"]


@dataclass
class AgentStat:
    name: str
    cost: float = 0.0
    tokens: int = 0
    series: list[float] = field(default_factory=list)  # daily cost, oldest first
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_create: int = 0

    @property
    def cache_share(self) -> float:
        denom = self.input_tokens + self.cache_read + self.cache_create
        return self.cache_read / denom if denom else 0.0

    @property
    def reuse(self) -> float | None:
        """How many times the average cached token was read back.

        None when the harness reports no cache writes at all - Codex and hermes
        report reads but never writes, and a bare 0.0x there would read as
        'never reused' when the truth is 'never measured'.
        """
        return self.cache_read / self.cache_create if self.cache_create else None


@dataclass
class ModelStat:
    name: str
    agent: str
    cost: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_create: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read + self.cache_create

    @property
    def cost_per_m_output(self) -> float:
        return self.cost / (self.output_tokens / 1e6) if self.output_tokens else 0.0

    @property
    def cost_per_m_total(self) -> float:
        t = self.total_tokens
        return self.cost / (t / 1e6) if t else 0.0


@dataclass
class Block:
    """One 5-hour billing window, or a gap between two of them.

    `end` is when the window closes; `actual_end` is when the last message
    landed. The span between start and actual_end is the only interval we can
    honestly claim work happened in.
    """

    start: datetime
    end: datetime
    actual_end: datetime
    cost: float = 0.0
    tokens: int = 0
    entries: int = 0
    models: list[str] = field(default_factory=list)
    is_active: bool = False
    is_gap: bool = False
    burn_per_hour: float = 0.0
    burn_per_min: float = 0.0
    proj_cost: float = 0.0
    proj_tokens: int = 0
    remaining_min: int = 0
    token_counts: dict = field(default_factory=dict)

    @property
    def active_hours(self) -> float:
        return max(0.0, (self.actual_end - self.start).total_seconds() / 3600)


def parse_blocks(raw: dict) -> list[Block]:
    out: list[Block] = []
    for b in (raw or {}).get("blocks") or []:
        start, end = parse_time(b.get("startTime")), parse_time(b.get("endTime"))
        if not start or not end:
            continue
        burn = b.get("burnRate") or {}
        proj = b.get("projection") or {}
        out.append(
            Block(
                start=start,
                end=end,
                actual_end=parse_time(b.get("actualEndTime")) or end,
                cost=b.get("costUSD", 0.0),
                tokens=b.get("totalTokens", 0),
                entries=b.get("entries", 0),
                models=list(b.get("models") or []),
                is_active=bool(b.get("isActive")),
                is_gap=bool(b.get("isGap")),
                burn_per_hour=burn.get("costPerHour", 0.0),
                burn_per_min=burn.get("tokensPerMinute", 0.0),
                proj_cost=proj.get("totalCost", 0.0),
                proj_tokens=proj.get("totalTokens", 0),
                remaining_min=proj.get("remainingMinutes", 0),
                token_counts=b.get("tokenCounts") or {},
            )
        )
    return sorted(out, key=lambda x: x.start)


@dataclass
class Metrics:
    total_cost: float = 0.0
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_create: int = 0
    agents: list[AgentStat] = field(default_factory=list)
    models: list[ModelStat] = field(default_factory=list)
    days: list[str] = field(default_factory=list)
    daily_cost: list[float] = field(default_factory=list)
    by_day: dict[str, float] = field(default_factory=dict)
    day_model: dict[str, dict[str, float]] = field(default_factory=dict)
    blocks: list[Block] = field(default_factory=list)
    active_block: Block | None = None
    # Reasoning tokens are reported by Codex alone, so these cover Codex only.
    unpriced_models: list[str] = field(default_factory=list)
    # No ccusage rate, so the cost is the harness's own logged figure.
    harness_priced_models: list[str] = field(default_factory=list)
    reasoning_total: int = 0
    reasoning_output_total: int = 0
    reasoning_by_model: dict[str, tuple[int, int]] = field(default_factory=dict)
    reasoning_agents: set[str] = field(default_factory=set)
    today_cost: float = 0.0
    yesterday_cost: float = 0.0
    streak_current: int = 0
    streak_best: int = 0
    session_count: int = 0
    active_cost: float = 0.0
    active_burn_per_hour: float = 0.0
    active_remaining_min: int = 0
    active_projected: float = 0.0

    @property
    def cache_share(self) -> float:
        """Cache reads as a share of everything fed into the model."""
        denom = self.input_tokens + self.cache_read + self.cache_create
        return self.cache_read / denom if denom else 0.0


def _anchor_day(days: list[str]) -> date:
    """The day the history ends on: today, not the last day with spend.

    ccusage only emits days that have usage, so after a quiet day the last row
    is yesterday or older. A row dated after the local today (a UTC day ahead
    of the clock) still wins, so no data is dropped off the end.
    """
    return max(date.today(), date.fromisoformat(days[-1]))


def day_window(days: list[str], values: dict[str, float], n: int = 30) -> list[float]:
    """Dense last-n-days series ending today, zero-filled so gaps read as gaps."""
    if not days:
        return []
    last = _anchor_day(days)
    span = [last - timedelta(days=i) for i in range(n - 1, -1, -1)]
    return [values.get(d.isoformat(), 0.0) for d in span]


def build_metrics(snap: Snapshot) -> Metrics:
    m = Metrics()
    sections = snap.sections or {}

    totals = sections.get("totals") or {}
    m.unpriced_models = list(totals.get("unpricedModels") or [])
    m.harness_priced_models = list(totals.get("harnessPricedModels") or [])
    m.total_cost = totals.get("totalCost", 0.0)
    m.total_tokens = totals.get("totalTokens", 0)
    m.input_tokens = totals.get("inputTokens", 0)
    m.output_tokens = totals.get("outputTokens", 0)
    m.cache_read = totals.get("cacheReadTokens", 0)
    m.cache_create = totals.get("cacheCreationTokens", 0)
    m.session_count = len(sections.get("session") or [])

    daily = sorted(
        (r for r in (sections.get("daily") or []) if r.get("period")),
        key=lambda r: r["period"],
    )
    m.days = [r["period"] for r in daily]
    m.daily_cost = [r.get("totalCost", 0.0) for r in daily]

    by_day_total = {r["period"]: r.get("totalCost", 0.0) for r in daily}
    m.by_day = by_day_total

    per_agent_series: dict[str, dict[str, float]] = {}
    stats: dict[str, AgentStat] = {}
    models: dict[tuple[str, str], ModelStat] = {}

    for row in daily:
        for a in row.get("agents") or []:
            name = a.get("agent", "?")
            per_agent_series.setdefault(name, {})[row["period"]] = a.get("totalCost", 0.0)
            st = stats.setdefault(name, AgentStat(name=name))
            st.cost += a.get("totalCost", 0.0)
            st.tokens += a.get("totalTokens", 0)
            st.input_tokens += a.get("inputTokens", 0)
            st.output_tokens += a.get("outputTokens", 0)
            st.cache_read += a.get("cacheReadTokens", 0)
            st.cache_create += a.get("cacheCreationTokens", 0)

            for mb in a.get("modelBreakdowns") or []:
                key = (name, mb.get("modelName", "?"))
                ms = models.setdefault(key, ModelStat(name=key[1], agent=name))
                ms.cost += mb.get("cost", 0.0)
                ms.input_tokens += mb.get("inputTokens", 0)
                ms.output_tokens += mb.get("outputTokens", 0)
                ms.cache_read += mb.get("cacheReadTokens", 0)
                ms.cache_create += mb.get("cacheCreationTokens", 0)
                day = m.day_model.setdefault(row["period"], {})
                day[key[1]] = day.get(key[1], 0.0) + mb.get("cost", 0.0)

    def rank(name: str) -> tuple[int, float]:
        idx = AGENT_ORDER.index(name) if name in AGENT_ORDER else len(AGENT_ORDER)
        return (idx, -stats[name].cost)

    for name, st in stats.items():
        st.series = day_window(m.days, per_agent_series.get(name, {}))
    m.agents = [stats[n] for n in sorted(stats, key=rank)]
    m.models = sorted(models.values(), key=lambda ms: -ms.cost)

    # Reasoning ("thinking") tokens live on session rows, and only Codex fills
    # them in - Claude and pi sessions report none at all.
    for s in sections.get("session") or []:
        meta = s.get("metadata") or {}
        r = meta.get("reasoningOutputTokens") or 0
        if not r:
            continue
        m.reasoning_agents.add(s.get("agent", "?"))
        m.reasoning_total += r
        m.reasoning_output_total += s.get("outputTokens", 0)
        used = s.get("modelsUsed") or []
        if len(used) == 1:  # multi-model sessions cannot be attributed honestly
            prev = m.reasoning_by_model.get(used[0], (0, 0))
            m.reasoning_by_model[used[0]] = (prev[0] + r, prev[1] + s.get("outputTokens", 0))

    if m.days:
        today = _anchor_day(m.days)
        m.today_cost = by_day_total.get(today.isoformat(), 0.0)
        m.yesterday_cost = by_day_total.get((today - timedelta(days=1)).isoformat(), 0.0)

    # Streaks: consecutive calendar days that saw any spend at all.
    active_days = sorted(date.fromisoformat(d) for d, c in by_day_total.items() if c > 0)
    best = run = 0
    prev_day: date | None = None
    for d in active_days:
        run = run + 1 if prev_day and (d - prev_day).days == 1 else 1
        best = max(best, run)
        prev_day = d
    m.streak_best = best
    if active_days:
        gap = (date.today() - active_days[-1]).days
        m.streak_current = run if gap <= 1 else 0

    m.blocks = parse_blocks(snap.blocks)
    for b in m.blocks:
        if b.is_active:
            m.active_block = b
            m.active_cost = b.cost
            m.active_burn_per_hour = b.burn_per_hour
            m.active_remaining_min = b.remaining_min
            m.active_projected = b.proj_cost
            break

    return m
