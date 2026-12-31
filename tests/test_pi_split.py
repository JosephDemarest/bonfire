"""Splitting ccusage's one `pi` agent into the harnesses that really ran."""

import json

from bonfire.formatting import short_model, split_tag
from bonfire.snapshot import ROW_FIELDS, split_pi_family
from bonfire.theme import _FALLBACK_COLORS, agent_color


def _agent(name: str, tokens: int, cost: float, models: list[str]) -> dict:
    """One agent row shaped like ccusage's, with its numbers spread over models."""
    return {
        "agent": name,
        "totalTokens": tokens,
        "totalCost": cost,
        "inputTokens": tokens,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheCreationTokens": 0,
        "modelsUsed": list(models),
        "modelBreakdowns": [
            {
                "modelName": m,
                "cost": cost / len(models),
                "inputTokens": tokens // len(models),
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheCreationTokens": 0,
            }
            for m in models
        ],
    }


def _sections(rows: list[tuple[str, list[dict]]], sessions: list[dict]) -> dict:
    """A sections blob with rows and totals summed the way ccusage sums them."""
    daily = []
    for period, agents in rows:
        row = {"agent": "all", "period": period, "agents": agents}
        for f in ROW_FIELDS:
            row[f] = sum(a.get(f, 0) for a in agents)
        daily.append(row)
    return {
        "daily": daily,
        "session": sessions,
        "totals": {f: sum(r[f] for r in daily) for f in ROW_FIELDS},
    }


def _session(agent: str, sid: str, models: list[str]) -> dict:
    return {
        "agent": agent,
        "period": sid,
        "modelsUsed": list(models),
        "outputTokens": 5,
        "metadata": {},
    }


SOL = "[pi] gpt-5.6-sol"


def _fixture():
    """Main pass sees one combined `pi`; two sub-passes see their own halves.

    Both sub-passes also report hermes, exactly as the real ones do - ccusage
    finds it on its own regardless of PI_AGENT_DIR. Counting it twice would
    inflate the totals, so it has to be ignored.
    """
    main = _sections(
        [
            (
                "2026-09-01",
                [
                    _agent("claude", 100_000, 1.0, ["claude-opus-5"]),
                    _agent("pi", 30_000, 3.0, [SOL]),
                ],
            ),
            ("2026-09-02", [_agent("pi", 70_000, 7.0, [SOL])]),
        ],
        [
            _session("pi", "s1", [SOL]),
            _session("claude", "s2", ["claude-opus-5"]),
            _session("pi", "s3", [SOL]),
        ],
    )
    omp = _sections(
        [
            ("2026-09-01", [_agent("pi", 20_000, 2.0, [SOL]), _agent("hermes", 9, 0.9, ["h"])]),
            ("2026-09-02", [_agent("pi", 50_000, 5.0, [SOL])]),
        ],
        [_session("pi", "s1", [SOL]), _session("hermes", "h1", ["h"])],
    )
    ompx = _sections(
        [("2026-09-01", [_agent("pi", 10_000, 1.0, [SOL]), _agent("hermes", 9, 0.9, ["h"])])],
        [_session("pi", "s3", [SOL])],
    )
    ompx["daily"][0]["agents"].append(_agent("pi", 20_000, 2.0, [SOL]))
    return main, {"omp": omp, "ompx": ompx}


def test_split() -> None:

    main, subs = _fixture()
    before = main["totals"]["totalTokens"]
    note = split_pi_family(main, subs)
    assert note is None, "a clean split reports no problem"

    agents = {}
    for row in main["daily"]:
        for a in row["agents"]:
            agents[a["agent"]] = agents.get(a["agent"], 0) + a["totalTokens"]
    assert "pi" not in agents, "the combined pi row is gone"
    assert agents.get("omp") == 70_000 and agents.get("ompx") == 30_000, (
        "omp and ompx appear with their own totals"
    )
    assert agents.get("claude") == 100_000, "untouched harnesses are untouched"
    assert "hermes" not in agents, "hermes is not double-counted from the sub-passes"
    assert main["totals"]["totalTokens"] == before, "no tokens were created or lost"
    assert all(main["totals"][f] == sum(r[f] for r in main["daily"]) for f in ROW_FIELDS), (
        "totals still equal the sum of the daily rows"
    )
    assert all(
        r[f] == sum(a.get(f, 0) for a in r["agents"]) for r in main["daily"] for f in ROW_FIELDS
    ), "each row still equals the sum of its agents"

    names = {
        mb["modelName"]
        for r in main["daily"]
        for a in r["agents"]
        for mb in a.get("modelBreakdowns", [])
    }
    assert {"[omp] gpt-5.6-sol", "[ompx] gpt-5.6-sol"} <= names, (
        "model names are retagged to the real harness"
    )
    assert SOL not in names, "no orphaned [pi] tag survives where pi did not run"
    assert not any(
        mb["modelName"] == SOL for r in main["daily"] for mb in r.get("modelBreakdowns", [])
    ), "row-level model lists are rebuilt too"
    sess = sorted(s["agent"] for s in main["session"])
    assert sess == ["claude", "omp", "ompx"], "sessions are relabelled, not duplicated"
    assert all(SOL not in (s.get("modelsUsed") or []) for s in main["session"]), (
        "session model lists are retagged"
    )

    # A sub-pass that failed leaves the combined row alone rather than
    # publishing a split that is missing a harness.
    main, subs = _fixture()
    snapshot = json.dumps(main, sort_keys=True)
    note = split_pi_family(main, {"omp": subs["omp"], "ompx": None})
    assert bool(note), "a failed sub-pass abandons the split"
    assert note and "ompx" in note, "the failure names the harness"
    assert json.dumps(main, sort_keys=True) == snapshot, (
        "an abandoned split leaves the data byte-identical"
    )

    # Numbers that do not add up mean a tree was missed; same rule.
    main, subs = _fixture()
    snapshot = json.dumps(main, sort_keys=True)
    note = split_pi_family(main, {"omp": subs["omp"]})
    assert bool(note), "a short split is abandoned rather than published"
    assert json.dumps(main, sort_keys=True) == snapshot, "drift is left untouched too"

    # Drift inside the tolerance is a file that grew mid-refresh, not an error.
    main, subs = _fixture()
    subs["omp"]["daily"][0]["agents"][0]["totalTokens"] += 1  # a file that grew
    assert split_pi_family(main, subs) is None, "drift within tolerance still splits"

    empty = _sections([("2026-09-01", [_agent("claude", 5, 0.5, ["claude-opus-5"])])], [])
    assert split_pi_family(empty, {}) is None, "no pi-family usage at all is a clean no-op"

    assert split_tag("[ompx] gpt-5.6-sol") == ("ompx", "gpt-5.6-sol"), "tag_split reads a tag"
    assert split_tag("claude-opus-5") == ("", "claude-opus-5"), (
        "tag_split leaves untagged names alone"
    )
    assert short_model("[ompx] gpt-5.6-sol") != short_model("gpt-5.6-sol"), (
        "short_model keeps the harness distinct"
    )
    assert (
        agent_color("some-new-harness") == agent_color("some-new-harness")
        and agent_color("some-new-harness") in _FALLBACK_COLORS
    ), "a fallback colour is stable across processes"
