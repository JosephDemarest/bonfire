"""One refresh of the aggregate data: fetch, split, merge and cache it."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bonfire.ccusage import (
    CCUSAGE_PIN,
    MAX_PARALLEL,
    SECTIONS,
    pi_roots,
    remote_hosts,
    run_ccusage,
    sub_env,
)
from bonfire.formatting import ago, compact
from bonfire.paths import state_dir
from bonfire.remote import mirror_claude, run_remote_ccusage

CACHE_TTL = 180.0  # seconds before cached data is considered stale
SNAPSHOT_VERSION = 6  # new prices invalidate cached cost estimates


@dataclass
class Snapshot:
    """One fetch of ccusage data, plus when it was taken."""

    sections: dict = field(default_factory=dict)
    blocks: dict = field(default_factory=dict)
    fetched_at: float = 0.0
    error: str | None = None
    # Set when the pi family could not be split into pi/omp/ompx, saying why.
    # It describes the data, so it is cached alongside it.
    split_note: str | None = None
    sections_at: float = 0.0
    blocks_at: float = 0.0
    sections_error: str | None = None
    blocks_error: str | None = None
    # Per remote host: {"at", "error", "mirror_at", "mirror_error"}. Small, so
    # clients get it; `remote` holds each host's last good sections, already
    # merged into `sections`, and stays with the collector and its cache.
    hosts: dict = field(default_factory=dict)
    remote: dict = field(default_factory=dict)

    @property
    def age(self) -> float:
        return time.time() - self.fetched_at if self.fetched_at else float("inf")

    @property
    def is_stale(self) -> bool:
        return self.age > CACHE_TTL

    @property
    def empty(self) -> bool:
        return not self.sections and not self.blocks


def load_cached() -> Snapshot:
    path = state_dir() / "snapshot.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("version") != SNAPSHOT_VERSION or raw.get("ccusage_version") != CCUSAGE_PIN:
            return Snapshot()  # layout, pricing, or parser changed
        sections, blocks = raw.get("sections", {}), raw.get("blocks", {})
        if not isinstance(sections, dict) or not isinstance(blocks, dict):
            return Snapshot()
        at = raw.get("fetched_at", 0.0)
        if not isinstance(at, (int, float)) or at < 0:
            return Snapshot()
        hosts, remote = raw.get("hosts", {}), raw.get("remote", {})
        return Snapshot(
            sections=sections,
            blocks=blocks,
            fetched_at=at,
            split_note=raw.get("split_note"),
            sections_at=raw.get("sections_at", at if sections else 0.0),
            blocks_at=raw.get("blocks_at", at if blocks else 0.0),
            hosts=hosts if isinstance(hosts, dict) else {},
            remote=remote if isinstance(remote, dict) else {},
        )
    except Exception:
        return Snapshot()


def save_cached(snap: Snapshot) -> None:
    path = state_dir() / "snapshot.json"
    payload = {
        "version": SNAPSHOT_VERSION,
        "ccusage_version": CCUSAGE_PIN,
        "sections": snap.sections,
        "blocks": snap.blocks,
        "fetched_at": snap.fetched_at,
        "split_note": snap.split_note,
        "sections_at": snap.sections_at,
        "blocks_at": snap.blocks_at,
        "hosts": snap.hosts,
        "remote": snap.remote,
    }
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix="snapshot-", suffix=".tmp", delete=False
    ) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


# Fields a daily row and the grand totals both carry. ccusage keeps them
# consistent - a row equals the sum of its agents, and totals equals the sum of
# the rows, to the last token - so re-summing them after a swap keeps that true
# by construction rather than by hope.
ROW_FIELDS = (
    "totalCost",
    "totalTokens",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheCreationTokens",
)

# A sub-pass and the main pass are separate ccusage runs a second or two apart,
# so a live session file can grow between them. Tolerate that much; anything
# larger means a tree was missed, not that one grew.
SPLIT_TOLERANCE = 0.005


def _retag(name: str, label: str) -> str:
    """Rewrite ccusage's "[pi] model" as "[omp] model" and friends."""
    return f"[{label}] {name[5:]}" if name.startswith("[pi] ") else name


def _relabel(row: dict, label: str) -> dict:
    """A copy of one `pi` row - daily or session - named for its real harness."""
    out = dict(row)
    out["agent"] = label
    out["modelsUsed"] = [_retag(x, label) for x in row.get("modelsUsed") or []]
    out["modelBreakdowns"] = [
        {**mb, "modelName": _retag(mb.get("modelName", "?"), label)}
        for mb in row.get("modelBreakdowns") or []
    ]
    return out


def _resum(target: dict, parts: Sequence[dict]) -> None:
    for f in ROW_FIELDS:
        target[f] = sum(p.get(f, 0) for p in parts)


def _resum_models(row: dict) -> None:
    """Rebuild a daily row's own model list from its relabelled agents.

    Nothing reads these today - build_metrics goes through the per-agent
    breakdowns - but leaving stale "[pi] " names behind in them would be a trap
    for whatever reads them next.
    """
    acc: dict[str, dict] = {}
    for a in row.get("agents") or []:
        for mb in a.get("modelBreakdowns") or []:
            name = mb.get("modelName", "?")
            cur = acc.setdefault(name, {"modelName": name})
            for k, v in mb.items():
                if k != "modelName" and isinstance(v, (int, float)):
                    cur[k] = cur.get(k, 0) + v
    row["modelBreakdowns"] = list(acc.values())
    row["modelsUsed"] = sorted(acc)


def split_pi_family(sections: dict, subs: Mapping[str, dict | None]) -> str | None:
    """Replace ccusage's single `pi` agent with one row per harness, in place.

    Each sub-pass covered exactly one session tree, so the `pi` rows it
    reported belong to that harness alone. Swapping them in for the combined
    row is a relabelling - every number stays ccusage's own.

    All-or-nothing: a partial split would either drop tokens or double-count
    them, and the combined `pi` row, coarse as it is, is at least true.
    Returns None on success, else a short reason it was abandoned.
    """
    missing = sorted(k for k, v in subs.items() if not v)
    if missing:
        return f"sub-pass failed for {', '.join(missing)}"
    passes: dict[str, dict] = {k: v for k, v in subs.items() if v}

    daily = sections.get("daily") or []
    combined = sum(
        a.get("totalTokens", 0)
        for row in daily
        for a in row.get("agents") or []
        if a.get("agent") == "pi"
    )

    parts: dict[str, list[dict]] = {}
    split_total = 0
    for label, sub in passes.items():
        for row in sub.get("daily") or []:
            for a in row.get("agents") or []:
                # Every sub-pass also sees hermes, which ccusage finds on its
                # own and which is emphatically not ours to relabel.
                if a.get("agent") != "pi":
                    continue
                parts.setdefault(row["period"], []).append(_relabel(a, label))
                split_total += a.get("totalTokens", 0)

    if not combined and not split_total:
        return None  # no pi-family usage at all - nothing to split
    drift = abs(split_total - combined) / max(combined, 1)
    if drift > SPLIT_TOLERANCE:
        return (
            f"{compact(split_total)} split vs {compact(combined)} combined, "
            f"{drift * 100:.1f}% apart"
        )

    by_period = {row["period"]: row for row in daily}
    for period in sorted(set(by_period) | set(parts)):
        row = by_period.get(period)
        if row is None:
            # A day only a sub-pass saw - a session opened mid-refresh.
            row = {"agent": "all", "period": period}
            daily.append(row)
        row["agents"] = [a for a in row.get("agents") or [] if a.get("agent") != "pi"] + parts.get(
            period, []
        )
        _resum(row, row["agents"])
        _resum_models(row)
    daily.sort(key=lambda r: r["period"])
    sections["daily"] = daily
    _resum(sections.setdefault("totals", {}), daily)

    kept = [s for s in sections.get("session") or [] if s.get("agent") != "pi"]
    for label, sub in passes.items():
        kept += [_relabel(s, label) for s in sub.get("session") or [] if s.get("agent") == "pi"]
    sections["session"] = kept
    return None


def classify_unpriced(sections: dict) -> None:
    """Split ccusage's unpriced list by what the cost column actually holds.

    The pricing config runs ccusage in calculate mode, so a model it has a rate
    for is priced from tokens. A model it has no rate for keeps the harness's
    own logged figure and is still listed as unpriced - real cost, not a gap.
    Only models whose cost is zero go on the unpriced list. Names come from the
    daily rows, which the pi split has already relabelled, so they match the
    model rows on screen.
    """
    cost: dict[str, float] = {}
    for row in sections.get("daily") or []:
        for a in row.get("agents") or []:
            for mb in a.get("modelBreakdowns") or []:
                if mb.get("missingPricing"):
                    name = mb.get("modelName", "?")
                    cost[name] = cost.get(name, 0.0) + (mb.get("cost") or 0.0)
    totals = sections.setdefault("totals", {})
    totals["unpricedModels"] = sorted(n for n, c in cost.items() if c <= 0)
    totals["harnessPricedModels"] = sorted(n for n, c in cost.items() if c > 0)


def _add_breakdowns(into: list[dict], more: Sequence[dict]) -> list[dict]:
    """Model breakdowns of both machines, one entry per model."""
    acc = {mb.get("modelName", "?"): mb for mb in into}
    for mb in more:
        name = mb.get("modelName", "?")
        cur = acc.get(name)
        if cur is None:
            acc[name] = dict(mb)
            continue
        for k, v in mb.items():
            if isinstance(v, bool):
                cur[k] = bool(cur.get(k)) or v
            elif isinstance(v, (int, float)):
                cur[k] = cur.get(k, 0) + v
    return list(acc.values())


def merge_host(sections: dict, other: dict, host: str) -> None:
    """Fold another machine's ccusage sections into this one's, in place.

    Same day, same agent, same model add up; new ones are appended. Rows and
    totals are re-summed from their parts afterwards, so the invariant that a
    row is the sum of its agents still holds. `other` is left untouched: it is
    the cached copy the next refresh merges again if the host is unreachable.
    Sessions keep their own rows, tagged with the host they ran on.
    """
    other = copy.deepcopy(other)
    daily = sections.setdefault("daily", [])
    by_period = {row["period"]: row for row in daily}
    for row in other.get("daily") or []:
        mine = by_period.get(row["period"])
        if mine is None:
            mine = {"agent": "all", "period": row["period"], "agents": []}
            daily.append(mine)
            by_period[row["period"]] = mine
        agents = mine.setdefault("agents", [])
        by_name = {a.get("agent"): a for a in agents}
        for a in row.get("agents") or []:
            cur = by_name.get(a.get("agent"))
            if cur is None:
                agents.append(a)
                by_name[a.get("agent")] = a
                continue
            for f in ROW_FIELDS:
                cur[f] = cur.get(f, 0) + a.get(f, 0)
            cur["modelBreakdowns"] = _add_breakdowns(
                cur.get("modelBreakdowns") or [], a.get("modelBreakdowns") or []
            )
            cur["modelsUsed"] = sorted(
                set(cur.get("modelsUsed") or []) | set(a.get("modelsUsed") or [])
            )
        _resum(mine, agents)
        _resum_models(mine)
    daily.sort(key=lambda r: r["period"])
    _resum(sections.setdefault("totals", {}), daily)
    sections.setdefault("session", []).extend(
        {**s, "host": host} for s in other.get("session") or []
    )


def fetch_fresh(previous: Snapshot | None = None) -> Snapshot:
    """One refresh: the main pass, a sub-pass per pi-family tree, and blocks.

    The sub-passes exist only because ccusage collapses pi, omp and ompx into
    one agent. They run alongside the main pass rather than after it, so a
    refresh still costs roughly one pass of wall time instead of five.

    Each remote host adds a mirror of its Claude logs, synced before the local
    passes read it, and a ccusage pass of its own over the rest, run there and
    alongside everything here. A host that cannot be reached is not an error:
    its last good numbers stay in, and `hosts` says how old they are.
    """
    old = previous or load_cached()
    hosts = remote_hosts()
    status = {h: dict(old.hosts.get(h) or {}) for h in hosts}
    remote = {h: old.remote[h] for h in hosts if h in old.remote}

    roots = pi_roots()
    daily_args = ["daily", "--by-agent", "--sections", SECTIONS]
    jobs: dict[str, Any] = {
        "main": lambda: run_ccusage(daily_args),
        "blocks": lambda: run_ccusage(["blocks"]),
    }
    for label, path in roots:
        jobs[label] = lambda p=path: run_ccusage(daily_args, env=sub_env(p))

    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(len(hosts), 1)) as far:
        far_futures = {far.submit(run_remote_ccusage, h): h for h in hosts}
        for host in hosts:
            try:
                mirror_claude(host)
                status[host].update(mirror_at=time.time(), mirror_error=None)
            except Exception as exc:
                status[host]["mirror_error"] = f"{type(exc).__name__}: {exc}"[:160]
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
            futures = {pool.submit(fn): key for key, fn in jobs.items()}
            for fut in as_completed(futures):
                key = futures[fut]
                try:
                    results[key] = fut.result()
                except Exception as exc:
                    errors[key] = f"{type(exc).__name__}: {exc}"[:120]
        for fut in as_completed(far_futures):
            host = far_futures[fut]
            try:
                remote[host] = fut.result()
                status[host].update(at=time.time(), error=None)
            except Exception as exc:
                status[host]["error"] = f"{type(exc).__name__}: {exc}"[:160]

    now = time.time()
    sections = results.get("main", old.sections)
    blocks = results.get("blocks", old.blocks)
    if "main" in results and (
        not isinstance(sections, dict)
        or not isinstance(sections.get("daily"), list)
        or not isinstance(sections.get("session"), list)
        or not isinstance(sections.get("totals"), dict)
    ):
        errors["main"] = "invalid sections JSON"
        sections = old.sections
    if "blocks" in results and (
        not isinstance(blocks, dict) or not isinstance(blocks.get("blocks"), list)
    ):
        errors["blocks"] = "invalid blocks JSON"
        blocks = old.blocks
    note = old.split_note
    if "main" in results and "main" not in errors:
        try:
            note = split_pi_family(sections, {label: results.get(label) for label, _ in roots})
            for host in hosts:
                if host in remote:
                    merge_host(sections, remote[host], host)
            classify_unpriced(sections)
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            errors["main"] = f"invalid sections JSON: {type(exc).__name__}"
            sections = old.sections
            note = old.split_note
    snap = Snapshot(
        sections=sections,
        blocks=blocks,
        fetched_at=now
        if (
            ("main" in results and "main" not in errors)
            or ("blocks" in results and "blocks" not in errors)
        )
        else old.fetched_at,
        split_note=note,
        sections_at=now if "main" in results and "main" not in errors else old.sections_at,
        blocks_at=now if "blocks" in results and "blocks" not in errors else old.blocks_at,
        sections_error=errors.get("main"),
        blocks_error=errors.get("blocks"),
        hosts=status,
        remote=remote,
    )
    snap.error = "; ".join(f"{k}: {v}" for k, v in errors.items()) or None
    try:
        save_cached(snap)
    except Exception:
        pass  # a cache write failure must never take the app down
    return snap


def host_seen(st: dict) -> float:
    """When a host's numbers were last whole: the older of its two transfers."""
    return min(st.get("at") or 0.0, st.get("mirror_at") or 0.0)


def host_notes(snap: Snapshot) -> list[tuple[str, str]]:
    """(host, warning) per remote host; the warning is empty while it is current."""
    out = []
    for host, st in sorted((snap.hosts or {}).items()):
        if not (st.get("error") or st.get("mirror_error")):
            out.append((host, ""))
        elif host_seen(st):
            out.append((host, f"{host} as of {ago(time.time() - host_seen(st))}"))
        elif st.get("at") or st.get("mirror_at"):
            out.append((host, f"{host} partly included"))
        else:
            out.append((host, f"{host} not included"))
    return out
