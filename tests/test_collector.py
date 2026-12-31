"""Collector API and independent source failure regression tests."""

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from bonfire import ccusage, collector
from bonfire import snapshot as data
from bonfire.client import _request
from bonfire.tailer import Tailer, TickEvent


class FakeTailer:
    def __init__(self):
        self.primed = False
        self.quota = {}
        self.live_warning = ""
        self.events = []

    def poll(self):
        self.primed = True
        events, self.events = self.events, []
        return events


class CollectorTests(unittest.TestCase):
    def test_partial_aggregate_keeps_successful_sections_and_old_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = data.Snapshot(
                sections={"daily": []},
                blocks={"blocks": [1]},
                fetched_at=100,
                sections_at=100,
                blocks_at=100,
            )

            def runner(args, **kwargs):
                if args[0] == "blocks":
                    raise TimeoutError("blocks timeout")
                return {"daily": [], "session": [], "totals": {"totalTokens": 3}}

            with (
                patch.object(data, "pi_roots", return_value=[]),
                patch.object(data, "remote_hosts", return_value=[]),
                patch.object(data, "run_ccusage", side_effect=runner),
                patch.object(data, "state_dir", return_value=Path(tmp)),
            ):
                fresh = data.fetch_fresh(old)
                self.assertEqual(fresh.sections["totals"]["totalTokens"], 3)
                self.assertEqual(fresh.blocks, old.blocks)
                self.assertGreater(fresh.sections_at, old.sections_at)
                self.assertEqual(fresh.blocks_at, old.blocks_at)
                self.assertIn("blocks timeout", fresh.blocks_error or "")
                cached = data.load_cached()
                self.assertEqual(cached.blocks, old.blocks)
                self.assertEqual(cached.sections, fresh.sections)

    def test_cache_legacy_and_corrupt(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(data, "state_dir", return_value=Path(tmp)),
        ):
            path = Path(tmp) / "snapshot.json"
            path.write_text("{", encoding="utf-8")
            self.assertTrue(data.load_cached().empty)
            path.write_text(
                json.dumps(
                    {
                        "version": data.SNAPSHOT_VERSION,
                        "ccusage_version": data.CCUSAGE_PIN,
                        "sections": {"totals": {"totalTokens": 8}},
                        "blocks": {},
                        "fetched_at": 123,
                    }
                ),
                encoding="utf-8",
            )
            snap = data.load_cached()
            self.assertEqual(snap.sections_at, 123)
            self.assertEqual(snap.sections["totals"]["totalTokens"], 8)

    def test_bad_record_does_not_hide_later_response(self):
        tailer = Tailer(antigravity_roots=[])
        records = "\n".join(
            (
                json.dumps({"type": "assistant", "message": "invalid"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "message": {
                            "id": "good",
                            "model": "claude-test",
                            "usage": {"input_tokens": 2, "output_tokens": 5},
                        },
                    }
                ),
            )
        )
        events = tailer._parse("claude", "unused.jsonl", records)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].output, 5)

    def test_blocks_success_when_sections_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = data.Snapshot(
                sections={"totals": {"totalTokens": 9}},
                blocks={"blocks": []},
                fetched_at=100,
                sections_at=100,
                blocks_at=100,
            )

            def runner(args, **kwargs):
                if args[0] == "daily":
                    raise RuntimeError("daily failed")
                return {"blocks": [{"id": "new"}]}

            with (
                patch.object(data, "pi_roots", return_value=[]),
                patch.object(data, "remote_hosts", return_value=[]),
                patch.object(data, "run_ccusage", side_effect=runner),
                patch.object(data, "state_dir", return_value=Path(tmp)),
            ):
                fresh = data.fetch_fresh(old)
            self.assertEqual(fresh.sections, old.sections)
            self.assertEqual(fresh.blocks["blocks"][0]["id"], "new")
            self.assertEqual(fresh.sections_at, old.sections_at)
            self.assertGreater(fresh.blocks_at, old.blocks_at)

    def test_ccusage_timeout_reaps_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            sleeper = Path(tmp) / "sleep.py"
            sleeper.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
            with patch.object(
                ccusage, "resolve_ccusage", return_value=[sys.executable, str(sleeper)]
            ):
                with self.assertRaises(TimeoutError):
                    ccusage.run_ccusage(["daily"], timeout=0.1)
            self.assertFalse(ccusage._children)

    def test_ccusage_timeout_also_kills_what_a_launcher_started(self):
        """bun and npx are launchers: the real program is their child, and it
        inherits our pipe. Killing only the launcher used to hang the refresh."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            started, survived = base / "started", base / "survived"
            program = base / "program.py"
            program.write_text(
                "import pathlib, time\n"
                f"pathlib.Path({str(started)!r}).touch()\n"
                "time.sleep(6)\n"
                f"pathlib.Path({str(survived)!r}).touch()\n",
                encoding="utf-8",
            )
            launcher = base / "launcher.py"
            launcher.write_text(
                f"import subprocess, sys\nsubprocess.run([sys.executable, {str(program)!r}])\n",
                encoding="utf-8",
            )
            argv = [sys.executable, str(launcher)]
            with patch.object(ccusage, "resolve_ccusage", return_value=argv):
                begun = time.monotonic()
                with self.assertRaises(TimeoutError):
                    ccusage.run_ccusage(["daily"], timeout=3)
            self.assertLess(time.monotonic() - begun, 5.5, "the refresh waited on an orphan")
            self.assertTrue(started.exists(), "the grandchild never ran, so nothing was proved")
            time.sleep(max(0.0, begun + 9.5 - time.monotonic()))
            self.assertFalse(survived.exists(), "the grandchild outlived its launcher")

    def test_http_auth_live_and_lease(self):
        tailer = FakeTailer()
        now = time.time()
        tailer.events = [
            TickEvent(
                datetime.fromtimestamp(now).astimezone(),
                "codex",
                "gpt-test",
                output=17,
                event_id="turn-1",
                seen_at=now,
            )
        ]
        state = collector.Collector(
            tailer=tailer,
            fetcher=lambda _: data.Snapshot(),
            loader=lambda: data.Snapshot(),
            idle_exit=0.5,
        )
        state.next_aggregate = now + 100
        state.step()
        server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(state, "secret"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        info = {"port": server.server_port, "token": "secret"}
        try:
            snap = _request(info, "/v1/snapshot")
            activity = _request(info, "/v1/activity")
            self.assertEqual(snap["live"]["events"][0]["output"], 17)
            self.assertEqual(snap["live"]["roster"][1]["harness"], "codex")
            self.assertEqual(snap["live"]["roster"][1]["turns_60s"], 1)
            self.assertEqual(snap["live"]["series"]["codex"][-1], 17)
            self.assertNotIn("sections", activity["aggregate"])
            self.assertNotIn("blocks", activity["aggregate"])
            self.assertEqual(activity["live"]["events"][0]["id"], snap["live"]["events"][0]["id"])
            self.assertEqual(snap["health"]["client_count"], 0)
            _request(info, "/v1/heartbeat", {"client_id": "test"})
            self.assertEqual(_request(info, "/v1/health")["client_count"], 1)
            self.assertTrue(_request(info, "/v1/refresh", {})["queued"])
            self.assertFalse(_request(info, "/v1/refresh", {})["queued"])
            _request(info, "/v1/release", {"client_id": "test"})
            self.assertEqual(_request(info, "/v1/health")["client_count"], 0)
            with self.assertRaises(HTTPError) as missing_release:
                _request(info, "/v1/release", {})
            self.assertEqual(missing_release.exception.code, 400)
            with self.assertRaises(HTTPError) as invalid_heartbeat:
                _request(info, "/v1/heartbeat", {"client_id": 7})
            self.assertEqual(invalid_heartbeat.exception.code, 400)
            with self.assertRaises(HTTPError) as error:
                _request({"port": server.server_port, "token": "wrong"}, "/v1/health")
            self.assertEqual(error.exception.code, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_idle_exit_without_clients(self):
        state = collector.Collector(
            tailer=FakeTailer(),
            fetcher=lambda _: data.Snapshot(),
            loader=lambda: data.Snapshot(),
            idle_exit=0.01,
        )
        state.next_aggregate = time.time() + 100
        state.idle_since = time.time() - 1
        state.step()
        self.assertTrue(state.stop.is_set())

    def test_leases_survive_sleep_and_resume(self):
        clock = [1000.0]
        with patch.object(collector.time, "time", lambda: clock[0]):
            state = collector.Collector(
                tailer=FakeTailer(),
                fetcher=lambda _: data.Snapshot(),
                loader=lambda: data.Snapshot(),
            )
            state.next_aggregate = 1e18
            state.heartbeat("deck")
            state.step()
            clock[0] += 600  # the PC slept for ten minutes
            state.step()
            self.assertEqual(list(state.clients), ["deck"])
            self.assertFalse(state.stop.is_set())
            # A client that never comes back still expires on the normal schedule.
            for _ in range(int(collector.HEARTBEAT_EXPIRY) + 1):
                clock[0] += 1
                state.step()
            self.assertEqual(state.clients, {})
            self.assertFalse(state.stop.is_set())
            for _ in range(int(collector.IDLE_EXIT)):
                clock[0] += 1
                state.step()
            self.assertTrue(state.stop.is_set())

    def test_contended_lock_returns_false_in_another_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            holder = collector.UserLock(path)
            self.assertTrue(holder.acquire())
            try:
                probe = (
                    "import sys, pathlib; from bonfire.collector import UserLock; "
                    "print(UserLock(pathlib.Path(sys.argv[1])).acquire(wait=0.3))"
                )
                result = subprocess.run(
                    [sys.executable, "-c", probe, str(path)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    (result.returncode, result.stdout.strip()), (0, "False"), result.stderr
                )
            finally:
                holder.close()
            relock = collector.UserLock(path)
            self.assertTrue(relock.acquire())
            relock.close()

    def test_lock_waits_for_a_predecessor_to_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            holder = collector.UserLock(path)
            self.assertTrue(holder.acquire())
            threading.Timer(0.3, holder.close).start()
            successor = collector.UserLock(path)
            self.assertTrue(successor.acquire(wait=3.0))
            successor.close()

    def test_startup_failure_releases_the_lock_instead_of_hanging(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state = collector.Collector(tailer=FakeTailer(), loader=lambda: data.Snapshot())
            # serve() stops owned processes on the way out, which latches a
            # process-wide flag; later tests in this run still need to spawn.
            self.addCleanup(ccusage._shutdown.clear)
            outcome = []

            def run():
                try:
                    collector.serve(directory=directory, collector=state)
                except PermissionError as exc:
                    outcome.append(exc)

            with patch.object(collector, "_replace", side_effect=PermissionError("in use")):
                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), "serve() hung after a startup failure")
            self.assertEqual(len(outcome), 1)
            relock = collector.UserLock(directory / "collector.lock")
            self.assertTrue(relock.acquire())
            relock.close()
            self.assertEqual(list(directory.glob("runtime*")), [])

    def test_get_failure_answers_500(self):
        state = collector.Collector(tailer=FakeTailer(), loader=lambda: data.Snapshot())
        state.quota = {"codex": float("nan")}  # the strict encoder refuses this
        server = ThreadingHTTPServer(("127.0.0.1", 0), collector.make_handler(state, "secret"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with self.assertLogs(level="ERROR") as logged, self.assertRaises(HTTPError) as error:
                _request({"port": server.server_port, "token": "secret"}, "/v1/activity")
            self.assertEqual(error.exception.code, 500)
            self.assertIn("GET /v1/activity failed", logged.output[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_health_identifies_partial_source_failure(self):
        cache = data.Snapshot(
            sections={"daily": []},
            blocks={"blocks": []},
            fetched_at=10,
            sections_at=10,
            blocks_at=10,
            blocks_error="timeout",
            error="blocks: timeout",
        )
        state = collector.Collector(tailer=FakeTailer(), loader=lambda: cache)
        state.aggregate_error = cache.error
        status = state.snapshot(light=True)["health"]
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["sources"]["sections"]["status"], "ok")
        self.assertEqual(status["sources"]["blocks"]["status"], "error")
        self.assertEqual(status["sources"]["live"]["status"], "unobserved")
