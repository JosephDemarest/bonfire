"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
import time
from contextlib import closing

from bonfire import __version__
from bonfire.app import Bonfire
from bonfire.ccusage import CCUSAGE_TIMEOUT
from bonfire.client import CollectorClient
from bonfire.formatting import ago, compact, money
from bonfire.metrics import build_metrics
from bonfire.preferences import MOTION_MODES
from bonfire.snapshot import Snapshot, host_notes, host_seen, load_cached
from bonfire.views import VIEWS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bonfire",
        description="Mission control for coding-agent usage: recorded response "
        "activity and API-equivalent cost estimates.",
    )
    parser.add_argument("--version", action="version", version=f"bonfire {__version__}")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="run on synthetic data; reads no logs and needs no ccusage",
    )
    parser.add_argument("--ascii", action="store_true", help="use ASCII chart marks")
    parser.add_argument("--snapshot", action="store_true", help="print headline numbers and exit")
    parser.add_argument(
        "--motion", choices=MOTION_MODES, help="override the saved motion preference"
    )
    parser.add_argument("--view", choices=[v.key for v in VIEWS], default="overview")
    parser.add_argument("--harness", choices=("codex", "claude"), help="filter recorded activity")
    parser.add_argument("--diagnostics", action="store_true", help="print collector health")
    args = parser.parse_args(argv)
    connect = CollectorClient
    if args.demo:
        # The collector's imports stay off the normal start-up path.
        from bonfire.demo import DemoClient

        connect = DemoClient
    if args.diagnostics:
        with closing(connect()) as client:
            print(json.dumps(client.snapshot()["health"], indent=2))
        return 0
    if args.snapshot:
        snap = Snapshot() if args.demo else load_cached()
        if snap.empty or snap.is_stale:
            with closing(connect()) as client:
                client.refresh()
                deadline = time.monotonic() + CCUSAGE_TIMEOUT + 10
                while True:
                    data = client.snapshot()["aggregate"]
                    snap = Snapshot(
                        **{k: data[k] for k in Snapshot.__dataclass_fields__ if k in data}
                    )
                    if not data.get("loading") or time.monotonic() >= deadline:
                        break
                    time.sleep(0.2)
            if snap.empty:
                print(
                    f"Bonfire: {snap.error or 'aggregate collection is still loading'}",
                    file=sys.stderr,
                )
                return 1
            if snap.error:
                print(f"warning: {snap.error}; showing retained readings", file=sys.stderr)
        m = build_metrics(snap)
        if args.demo:
            print("DEMO DATA")
        print(f"total     {money(m.total_cost)}  ({compact(m.total_tokens)} tokens)")
        print(f"cache     {m.cache_share * 100:.1f}% of input-side tokens")
        print(f"sessions  {m.session_count}")
        width = max((len(a.name) for a in m.agents), default=0)
        for a in m.agents:
            print(f"  {a.name:<{width}} {money(a.cost):>10}  {compact(a.tokens):>8} tok")
        if snap.split_note:
            print(f"note      pi family not split: {snap.split_note}")
        for host, warning in host_notes(snap):
            st = snap.hosts[host]
            seen = host_seen(st)
            print(
                "host      "
                + (
                    f"{warning} - {st.get('error') or st.get('mirror_error')}"
                    if warning
                    else f"{host} included, {ago(time.time() - seen) if seen else 'never'}"
                )
            )
        return 0

    options = {
        "ascii_mode": args.ascii,
        "motion": args.motion,
        "view": args.view,
        "harness": args.harness,
    }
    if args.demo:
        options |= {"client": connect(), "banner": "DEMO DATA"}
    Bonfire(**options).run()
    return 0
