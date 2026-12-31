"""Derived metrics against an independent recompute of the same snapshot."""

import collections
from datetime import date, timedelta

from helpers import plain

from bonfire.metrics import AgentStat, parse_blocks
from bonfire.panels import CacheLeverage, ThinkingShare


def test_totals_match_an_independent_rollup(metrics, snapshot) -> None:
    totals = snapshot.sections["totals"]
    assert abs(metrics.total_cost - totals["totalCost"]) < 1e-6, "total cost matches ccusage totals"
    assert metrics.total_tokens == totals["totalTokens"], "total tokens match ccusage totals"

    # Sum the per-agent daily rows by hand and compare to both our per-agent
    # figures and ccusage's own grand total.
    hand: dict[str, float] = {}
    for row in snapshot.sections["daily"]:
        for a in row.get("agents", []):
            hand[a["agent"]] = hand.get(a["agent"], 0.0) + a["totalCost"]
    ours = {a.name: a.cost for a in metrics.agents}
    assert set(hand) == set(ours) and all(abs(hand[k] - ours[k]) < 1e-6 for k in hand), (
        "per-agent costs match a hand rollup"
    )
    assert abs(sum(hand.values()) - totals["totalCost"]) < 0.01, (
        "agent costs sum to the grand total"
    )

    denom = totals["inputTokens"] + totals["cacheReadTokens"] + totals["cacheCreationTokens"]
    assert abs(metrics.cache_share - totals["cacheReadTokens"] / denom) < 1e-9, (
        "cache share recomputes"
    )

    # Streaks: recompute from scratch with a different algorithm (set walk).
    spend_days = {r["period"] for r in snapshot.sections["daily"] if r["totalCost"] > 0}
    best = 0
    for d in spend_days:
        y, mo, dd = map(int, d.split("-"))
        cur = date(y, mo, dd)
        if (cur - timedelta(days=1)).isoformat() in spend_days:
            continue  # not a run start
        n = 0
        while (cur + timedelta(days=n)).isoformat() in spend_days:
            n += 1
        best = max(best, n)
    assert metrics.streak_best == best, "longest streak matches an independent walk"

    assert {"omp", "ompx"} <= set(ours), "the pi family is reported as separate harnesses"
    assert all(len(a.series) == 30 for a in metrics.agents) if metrics.agents else False, (
        "sparkline length is the 30-day window"
    )


def test_model_aggregation(metrics, snapshot) -> None:
    hand: dict[tuple[str, str], float] = collections.defaultdict(float)
    out_hand: dict[tuple[str, str], int] = collections.defaultdict(int)
    for row in snapshot.sections["daily"]:
        for a in row.get("agents", []):
            for mb in a["modelBreakdowns"]:
                hand[(a["agent"], mb["modelName"])] += mb["cost"]
                out_hand[(a["agent"], mb["modelName"])] += mb["outputTokens"]
    ours = {(ms.agent, ms.name): ms.cost for ms in metrics.models}
    assert set(hand) == set(ours), "every (agent, model) pair is present"
    assert all(abs(hand[k] - ours[k]) < 1e-6 for k in hand), "per-model costs match a hand rollup"
    assert abs(sum(hand.values()) - metrics.total_cost) < 0.01, "model costs sum to the grand total"

    sample = max(metrics.models, key=lambda ms: ms.output_tokens)
    expected = sample.cost / (out_hand[(sample.agent, sample.name)] / 1e6)
    assert abs(sample.cost_per_m_output - expected) < 1e-6, "cost-per-million-output recomputes"


def test_cache_aggregation(metrics, snapshot) -> None:
    t = snapshot.sections["totals"]
    assert sum(a.cache_read for a in metrics.agents) == t["cacheReadTokens"], (
        "per-agent cache reads sum to the total"
    )
    assert sum(a.cache_create for a in metrics.agents) == t["cacheCreationTokens"], (
        "per-agent cache writes sum to the total"
    )
    assert all(0.0 <= a.cache_share <= 1.0 for a in metrics.agents), (
        "per-agent shares are all within 0..1"
    )
    hot = max(metrics.agents, key=lambda a: a.cache_read)
    assert abs((hot.reuse or 0) - hot.cache_read / hot.cache_create) < 1e-9, (
        "reuse multiple recomputes"
    )
    assert AgentStat(name="x", cache_read=5, cache_create=0).reuse is None, (
        "a harness that never reports cache writes yields None, not 0x"
    )
    silent = [a.name for a in metrics.agents if a.cache_create == 0]
    assert bool(silent), "silent harnesses are detected in the real data"
    panel = CacheLeverage()
    panel.metrics, panel.ascii_mode = metrics, False
    text = plain(str(panel.render()))
    assert "n/a" in text and "unmeasurable" in text, (
        "the panel prints n/a for them rather than 0.0x"
    )


def test_reasoning_tokens(metrics, snapshot) -> None:
    hand = sum(
        (s.get("metadata") or {}).get("reasoningOutputTokens", 0)
        for s in snapshot.sections["session"]
    )
    assert metrics.reasoning_total == hand, "reasoning total matches a hand sum"
    assert metrics.reasoning_agents and all(
        any(
            (s.get("metadata") or {}).get("reasoningOutputTokens")
            for s in snapshot.sections["session"]
            if s["agent"] == ag
        )
        for ag in metrics.reasoning_agents
    ), "reasoning is attributed to reporting agents only"
    multi = [
        s
        for s in snapshot.sections["session"]
        if (s.get("metadata") or {}).get("reasoningOutputTokens")
        and len(s.get("modelsUsed") or []) != 1
    ]
    attributed = sum(r for r, _ in metrics.reasoning_by_model.values())
    assert attributed == hand - sum(
        (s.get("metadata") or {}).get("reasoningOutputTokens", 0) for s in multi
    ), "multi-model sessions are excluded from per-model rows"
    assert all(r <= o for r, o in metrics.reasoning_by_model.values()), (
        "no per-model share exceeds 100%"
    )

    # A bar chart sorted by something other than the bar length reads as broken.
    panel = ThinkingShare()
    panel.metrics, panel.ascii_mode = metrics, False
    text = plain(str(panel.render()))
    shares = [
        float(tok.rstrip("%"))
        for line in text.splitlines()
        for tok in line.split()
        if tok.endswith("%") and "of output" not in line
    ]
    assert shares == sorted(shares, reverse=True), "rows are sorted by the share the bar draws"


def test_block_parsing(metrics, snapshot) -> None:
    raw = snapshot.blocks["blocks"]
    assert len(metrics.blocks) == len(raw), "every raw block is parsed"
    assert all(a.start <= b.start for a, b in zip(metrics.blocks, metrics.blocks[1:])), (
        "blocks come out in chronological order"
    )
    assert abs(sum(b.cost for b in metrics.blocks) - sum(b["costUSD"] for b in raw)) < 1e-9, (
        "costs survive parsing to the cent"
    )
    assert all(b.cost == 0 for b in metrics.blocks if b.is_gap), "gap blocks carry no cost"
    assert all(b.actual_end >= b.start for b in metrics.blocks), "actual end never precedes start"
    assert all(b.actual_end <= b.end + timedelta(seconds=1) for b in metrics.blocks), (
        "actual end never exceeds the scheduled window"
    )
    assert all(b.start.tzinfo is not None for b in metrics.blocks), (
        "timestamps are timezone-aware (needed for local-time folding)"
    )
    assert sum(1 for b in metrics.blocks if b.is_active) <= 1, "at most one block is active"
    assert parse_blocks({"blocks": [{"startTime": "nonsense"}, {}]}) == [], (
        "a malformed block is skipped, not fatal"
    )
