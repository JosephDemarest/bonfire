"""Opt-in reconciliation against a second, independent ccusage run.

    uv run pytest -m live

These read this machine's own session logs, so their numbers depend on where
they run. They are deselected by default and never run in CI.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from bonfire.ccusage import PRICING_CONFIG, ccusage_env, pi_roots, resolve_ccusage
from bonfire.formatting import split_tag
from bonfire.metrics import build_metrics
from bonfire.snapshot import SPLIT_TOLERANCE, Snapshot, fetch_fresh

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def fresh(tmp_path_factory) -> Snapshot:
    with pytest.MonkeyPatch.context() as patch:
        for name in ("LOCALAPPDATA", "XDG_CACHE_HOME"):
            patch.setenv(name, str(tmp_path_factory.mktemp("state")))
        snap = fetch_fresh(Snapshot())
    if snap.error or not snap.sections.get("daily"):
        pytest.skip(f"no usable ccusage data here: {snap.error or 'no usage'}")
    return snap


@pytest.fixture(scope="module")
def unsplit(fresh) -> dict:
    """What ccusage itself says, bypassing every Bonfire code path but the argv."""
    argv = [*resolve_ccusage(), "daily", "--by-agent", "--json", "--offline"]
    proc = subprocess.run(
        [*argv, "--config", str(PRICING_CONFIG)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=ccusage_env(),
        timeout=180,
    )
    return json.loads(proc.stdout[proc.stdout.find("{") :])


def test_totals_reconcile(fresh, unsplit):
    """The later call may only have grown, and only by what was burned meanwhile.

    It reads mirrored Claude logs but not what remote hosts summed on their
    side, so that share comes off the snapshot's total first.
    """
    far = sum((r.get("totals") or {}).get("totalCost", 0.0) for r in fresh.remote.values())
    mine = build_metrics(fresh).total_cost - far
    drift = unsplit["totals"]["totalCost"] - mine
    assert drift >= -0.01, "the independent total never falls below ours"
    assert drift < max(1.0, mine * 0.005), "drift is concurrent burn only"


def test_pi_family_split_reconciles(fresh, unsplit):
    """The relabelled harness rows must add back up to ccusage's one `pi` row."""
    labels = {label for label, _ in pi_roots()}
    rows = [a for r in unsplit["daily"] for a in r.get("agents", []) if a["agent"] == "pi"]
    combined = sum(a["totalTokens"] for a in rows)
    if not labels or not combined:
        pytest.skip("no pi-family sessions on this machine")
    assert fresh.split_note is None

    metrics = build_metrics(fresh)
    ours = [a for a in metrics.agents if a.name in labels]
    split = sum(a.tokens for a in ours)
    assert split <= combined, "the split never exceeds the combined ground truth"
    assert (combined - split) / combined < SPLIT_TOLERANCE
    combined_cost = sum(a["totalCost"] for a in rows)
    assert abs(sum(a.cost for a in ours) - combined_cost) / combined_cost < SPLIT_TOLERANCE
    tags = {split_tag(m.name)[0] for m in metrics.models if m.agent in labels}
    assert tags and tags <= labels, "every pi-family model carries its real harness tag"
