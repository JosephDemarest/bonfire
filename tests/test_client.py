"""Real-process discovery and client lease smoke test."""

import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bonfire import client


class ClientTests(unittest.TestCase):
    def test_snapshot_fetches_raw_aggregates_only_when_metadata_changes(self):
        connection = client.CollectorClient("cache")
        connection.info = {"port": 1, "token": "test"}
        calls = []
        activity_count = 0
        full_count = 0

        def request(_info, path, _body=None, **_kwargs):
            nonlocal activity_count, full_count
            calls.append(path)
            if path == "/v1/heartbeat" or path == "/v1/release":
                return {"ok": True}
            if path == "/v1/activity":
                activity_count += 1
                stamp = 2 if activity_count == 3 else 1
                return {
                    "schema_version": 1,
                    "generated_at": activity_count,
                    "aggregate": {
                        "sections_at": stamp,
                        "blocks_at": stamp,
                        "fetched_at": stamp,
                        "error": None,
                        "loading": False,
                    },
                    "live": {"events": [{"id": f"turn-{activity_count}"}]},
                    "health": {"pid": 42},
                }
            if path == "/v1/snapshot":
                full_count += 1
                return {
                    "schema_version": 1,
                    "generated_at": full_count,
                    "aggregate": {
                        "sections_at": full_count,
                        "blocks_at": full_count,
                        "fetched_at": full_count,
                        "error": None,
                        "loading": False,
                        "sections": {"total": full_count},
                        "blocks": {},
                    },
                    "live": {"events": [{"id": f"full-{full_count}"}]},
                    "health": {"pid": 42},
                }
            raise AssertionError(path)

        with patch.object(client, "_request", side_effect=request):
            connection.snapshot()
            second = connection.snapshot()
            third = connection.snapshot()
            connection.close()
        self.assertEqual(full_count, 2)
        self.assertEqual(second["aggregate"]["sections"], {"total": 1})
        self.assertEqual(second["live"]["events"][0]["id"], "turn-2")
        self.assertEqual(third["aggregate"]["sections"], {"total": 2})
        self.assertEqual(calls.count("/v1/activity"), 3)

    def test_close_releases_after_inflight_heartbeat(self):
        connection = client.CollectorClient("lease")
        connection.info = {"port": 1, "token": "test"}
        entered = threading.Event()
        proceed = threading.Event()
        order = []

        def request(_info, path, _body=None, **_kwargs):
            order.append(path)
            if path == "/v1/heartbeat":
                entered.set()
                self.assertTrue(proceed.wait(2))
            return {"ok": True}

        with patch.object(client, "_request", side_effect=request):
            heartbeat = threading.Thread(target=connection._heartbeat)
            heartbeat.start()
            self.assertTrue(entered.wait(2))
            closer = threading.Thread(target=connection.close)
            closer.start()
            proceed.set()
            heartbeat.join(2)
            closer.join(2)
        self.assertEqual(order, ["/v1/heartbeat", "/v1/release"])
        with self.assertRaises(RuntimeError):
            connection.snapshot()

    def test_concurrent_startup_uses_one_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            children = []
            original = subprocess.Popen

            def start(*args, **kwargs):
                child = original(*args, **kwargs)
                children.append(child)
                return child

            def attach(number):
                with client.CollectorClient(
                    f"parallel-{number}", directory=directory
                ) as connection:
                    return connection.snapshot()["health"]["pid"]

            try:
                with patch.object(client.subprocess, "Popen", side_effect=start):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        pids = list(pool.map(attach, (1, 2)))
                self.assertEqual(pids[0], pids[1])
                self.assertTrue(children)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                for child in children:
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)

    def test_two_clients_attach_to_one_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            child = None
            original = subprocess.Popen

            def start(*args, **kwargs):
                nonlocal child
                child = original(*args, **kwargs)
                return child

            try:
                with patch.object(client.subprocess, "Popen", side_effect=start):
                    a = client.CollectorClient("a", directory=directory)
                    first = a.snapshot()
                    b = client.CollectorClient("b", directory=directory)
                    second = b.snapshot()
                self.assertEqual(first["schema_version"], 1)
                self.assertEqual(first["health"]["pid"], second["health"]["pid"])
                self.assertEqual(b.snapshot()["health"]["client_count"], 2)
                self.assertIsInstance(a.refresh()["queued"], bool)
                a.close()
                self.assertEqual(b.snapshot()["health"]["client_count"], 1)
                b.close()
                self.assertIsNotNone(child)
            finally:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
