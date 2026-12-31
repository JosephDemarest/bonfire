"""Real Textual worker + HTTP tests, with controlled readers at the source seam."""

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import bonfire.app
from bonfire import ccusage, collector
from bonfire.activity import SharedActivity
from bonfire.app import Bonfire
from bonfire.client import CollectorClient
from bonfire.snapshot import Snapshot
from bonfire.tailer import TickEvent
from bonfire.widgets import ResponseFeed, StatTile


class Reader:
    primed = False
    quota = {}
    live_warning = ""

    def __init__(self):
        self.events = []

    def poll(self):
        self.primed = True
        events, self.events = self.events, []
        return events


class UICollectorTests(unittest.TestCase):
    def test_authoritative_counters_are_not_limited_by_display_rows(self):
        activity = SharedActivity(
            {
                "roster": [
                    {"harness": "codex", "output_60s": 10000, "turns_300s": 800},
                    {"harness": "claude", "output_60s": 20000, "turns_300s": 900},
                ],
                "events": [],
                "series": {},
            }
        )
        self.assertEqual(activity.output_rate(0), 30000)
        self.assertEqual(activity.turns(0), 1700)
        self.assertEqual(SharedActivity(activity.live, "codex").turns(0), 800)

    def test_workers_deliver_through_http_and_recover_after_failure(self):
        async def run_case(cache):
            release = threading.Event()
            reader = Reader()

            def fetch(old):
                release.wait(5)
                return old

            service = collector.Collector(
                tailer=reader, loader=lambda: cache, fetcher=fetch, live_interval=0.1
            )
            token = "test-token" * 6
            server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(service, token))
            server.daemon_threads = True
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                (path / "runtime.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "port": server.server_port,
                            "pid": os.getpid(),
                            "token": token,
                        }
                    )
                )
                http = threading.Thread(target=server.serve_forever, daemon=True)
                worker = threading.Thread(target=service.run, daemon=True)
                service.step()
                http.start()
                worker.start()
                client = CollectorClient(directory=path)
                try:
                    with (
                        patch.object(bonfire.app, "CollectorClient", return_value=client),
                        patch.object(bonfire.app, "load_cached", return_value=cache),
                    ):
                        app = Bonfire(motion="off", harness="codex")
                        start = time.monotonic()
                        async with app.run_test(size=(120, 36)) as pilot:
                            await pilot.pause(0.02)
                            self.assertLess(time.monotonic() - start, 2)
                            # First paint must be informative even before HTTP is ready.
                            self.assertTrue(app.query_one(StatTile).render())
                            deadline = time.monotonic() + 4
                            while app._collector_pid is None and time.monotonic() < deadline:
                                await asyncio.sleep(0.05)
                            self.assertIsNotNone(app._collector_pid, app.snapshot.error)
                            self.assertTrue(
                                app.loading,
                                repr(
                                    {
                                        "pid": app._collector_pid,
                                        "error": app.snapshot.error,
                                        "live_error": app._live_error,
                                        "server_loading": service.snapshot()["aggregate"][
                                            "loading"
                                        ],
                                        "workers": [str(w) for w in app.workers],
                                    }
                                ),
                            )
                            if cache.empty:
                                self.assertIn("--", str(app.query_one(StatTile).render()))
                            else:
                                self.assertEqual(app.metrics.total_cost, 5)
                            await pilot.press("2", "1")
                            reader.events = [
                                TickEvent(
                                    when=datetime.now().astimezone(),
                                    harness="codex",
                                    model="gpt-test",
                                    output=321,
                                    event_id="new-record",
                                )
                            ]
                            await pilot.pause(0.3)
                            app.poll_ticker()
                            await pilot.pause(0.2)
                            self.assertEqual(app.activity.output_rate(time.time()), 321)
                            self.assertEqual(len(app.query_one(ResponseFeed).events), 1)
                            app._collector_failed("temporary disconnect")
                            self.assertIn("temporary", app.snapshot.error or "")
                            app.poll_ticker()
                            await pilot.pause(0.2)
                            self.assertIsNone(app.snapshot.error)
                            self.assertEqual(app.activity.output_rate(time.time()), 321)
                            self.assertEqual(len(app.query_one(ResponseFeed).events), 1)
                    self.assertEqual(service.snapshot()["health"]["client_count"], 0)
                finally:
                    client.close()
                    release.set()
                    service.stop.set()
                    worker.join(2)
                    server.shutdown()
                    server.server_close()
                    http.join(2)
                    # This test starts/stops a service in-process; production uses a child.
                    ccusage._shutdown.clear()

        for label, cache in (
            ("missing-or-incompatible", Snapshot()),
            (
                "existing",
                Snapshot(
                    sections={"totals": {"totalCost": 5}, "daily": []},
                    fetched_at=time.time(),
                    sections_at=time.time(),
                ),
            ),
        ):
            with self.subTest(label=label):
                asyncio.run(run_case(cache))
