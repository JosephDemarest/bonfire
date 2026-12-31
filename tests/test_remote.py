"""Remote host usage: the merge, the log mirror and the far ccusage pass."""

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bonfire import ccusage, remote
from bonfire import snapshot as data


def agent(name, models):
    """An agent row whose fields are the sums of its model breakdowns."""
    mbs = [
        {
            "modelName": m,
            "inputTokens": t,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheCreationTokens": 0,
            "cost": c,
            **({"missingPricing": True} if c == 0 else {}),
        }
        for m, (t, c) in models.items()
    ]
    return {
        "agent": name,
        "inputTokens": sum(t for t, _ in models.values()),
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheCreationTokens": 0,
        "totalTokens": sum(t for t, _ in models.values()),
        "totalCost": sum(c for _, c in models.values()),
        "modelsUsed": sorted(models),
        "modelBreakdowns": mbs,
    }


def day(period, *agents):
    row = {"agent": "all", "period": period, "agents": list(agents)}
    data._resum(row, row["agents"])
    return row


def sections(*days, sessions=()):
    out = {"daily": list(days), "session": list(sessions), "totals": {}}
    data._resum(out["totals"], out["daily"])
    return out


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.local = sections(
            day("2026-10-18", agent("claude", {"opus": (100, 1.0)})),
            day(
                "2026-10-19",
                agent("claude", {"opus": (200, 2.0)}),
                agent("codex", {"sol": (50, 0.5)}),
            ),
            sessions=[{"agent": "claude", "period": "local-1", "totalTokens": 300}],
        )
        self.far = sections(
            day(
                "2026-10-19",
                agent("codex", {"sol": (30, 0.3), "free": (7, 0.0)}),
                agent("antigravity", {"argon": (5, 0.0)}),
            ),
            day("2026-10-20", agent("codex", {"sol": (10, 0.1)})),
            sessions=[{"agent": "codex", "period": "far-1", "totalTokens": 47}],
        )

    def test_same_day_agent_and_model_add_up(self):
        data.merge_host(self.local, self.far, "far")
        rows = {r["period"]: r for r in self.local["daily"]}
        self.assertEqual(
            [r["period"] for r in self.local["daily"]], ["2026-10-18", "2026-10-19", "2026-10-20"]
        )
        codex = next(a for a in rows["2026-10-19"]["agents"] if a["agent"] == "codex")
        self.assertEqual(codex["totalTokens"], 87)
        self.assertAlmostEqual(codex["totalCost"], 0.8)
        sol = next(mb for mb in codex["modelBreakdowns"] if mb["modelName"] == "sol")
        self.assertEqual(sol["inputTokens"], 80)
        self.assertEqual(codex["modelsUsed"], ["free", "sol"])
        free = next(mb for mb in codex["modelBreakdowns"] if mb["modelName"] == "free")
        self.assertIs(free["missingPricing"], True)
        self.assertEqual(
            {a["agent"] for a in rows["2026-10-19"]["agents"]}, {"claude", "codex", "antigravity"}
        )
        for row in self.local["daily"]:
            self.assertEqual(row["totalTokens"], sum(a["totalTokens"] for a in row["agents"]))
        self.assertEqual(self.local["totals"]["totalTokens"], 300 + 50 + 37 + 5 + 10)

    def test_sessions_are_tagged_and_the_cached_copy_is_left_alone(self):
        before = copy.deepcopy(self.far)
        data.merge_host(self.local, self.far, "far")
        self.assertEqual(self.far, before)
        far_rows = [s for s in self.local["session"] if s.get("host") == "far"]
        self.assertEqual([s["period"] for s in far_rows], ["far-1"])
        self.assertNotIn("host", self.local["session"][0])

    def test_unpriced_models_are_found_across_both_machines(self):
        data.merge_host(self.local, self.far, "far")
        data.classify_unpriced(self.local)
        self.assertEqual(self.local["totals"]["unpricedModels"], ["argon", "free"])


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.far = base / "far" / "projects"
        self.near = base / "near" / "claude"
        self.far.mkdir(parents=True)
        far = self.far

        def argv(host, args):
            return [sys.executable, "-I", str(remote.REMOTE_HELPER), *args, str(far)]

        self.patches = [
            patch.object(remote, "_remote_argv", side_effect=argv),
            patch.object(remote, "mirror_dir", return_value=self.near),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write(self, rel, payload, mode="wb"):
        path = self.far / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode) as f:
            f.write(payload)

    def assert_mirrored(self):
        for path in self.far.rglob("*.jsonl"):
            rel = path.relative_to(self.far)
            self.assertEqual((self.near / "projects" / rel).read_bytes(), path.read_bytes(), rel)

    def test_first_copy_then_only_what_grew(self):
        big = b"".join(b'{"n": %d}\n' % i for i in range(300_000))  # several chunks
        self.write("proj-a/s1.jsonl", big)
        self.write("proj-a/s1/subagents/agent-x.jsonl", b'{"a": 1}\n' * 50)
        self.write("proj-b/notes.txt", b"not a log")
        self.assertGreater(len(big), 2 * (1 << 20))
        self.assertEqual(remote.mirror_claude("far"), len(big) + 450)
        self.assert_mirrored()
        self.assertFalse((self.near / "projects" / "proj-b" / "notes.txt").exists())

        self.assertEqual(remote.mirror_claude("far"), 0)
        self.write("proj-a/s1.jsonl", b'{"late": true}\n', mode="ab")
        self.assertEqual(remote.mirror_claude("far"), 15)
        self.write("proj-a/s1/subagents/agent-x.jsonl", b'{"b": 2}\n')
        self.assertEqual(remote.mirror_claude("far"), 9)  # shorter: sent whole
        self.assert_mirrored()

    def test_cut_short_keeps_whole_chunks_and_says_so(self):
        frames = (
            json.dumps({"path": "p/a.jsonl", "offset": 0, "length": 5})
            + "\nhello"
            + json.dumps({"path": "p/b.jsonl", "offset": 0, "length": 10})
            + "\nabc"
        )
        script = f"import sys; sys.stdin.read(); sys.stdout.write({frames!r})"
        with patch.object(
            remote, "_remote_argv", return_value=[sys.executable, "-I", "-c", script]
        ):
            with self.assertRaisesRegex(RuntimeError, "cut short"):
                remote.mirror_claude("far")
        self.assertEqual((self.near / "projects" / "p" / "a.jsonl").read_bytes(), b"hello")
        self.assertFalse((self.near / "projects" / "p" / "b.jsonl").exists())

    def test_paths_outside_the_mirror_are_refused(self):
        root = Path(self.tmp.name)
        for rel in (
            "../x.jsonl",
            "/abs.jsonl",
            "a/../../b.jsonl",
            "c:/x.jsonl",
            "a\\..\\b.jsonl",
            "a/b.txt",
            "",
        ):
            with self.assertRaises(ValueError, msg=rel):
                remote._mirror_target(root, rel)
        self.assertEqual(
            remote._mirror_target(root, "p/s/agent.jsonl"), root / "p" / "s" / "agent.jsonl"
        )


class RemotePassTests(unittest.TestCase):
    def far(self, payload, code=0, stderr=""):
        script = (
            f"import sys; sys.stdin.buffer.read(); sys.stderr.write({stderr!r}); "
            f"sys.stdout.write({json.dumps(payload)!r}); sys.exit({code})"
        )
        return patch.object(
            remote, "_remote_argv", return_value=[sys.executable, "-I", "-c", script]
        )

    def test_good_envelope_returns_sections(self):
        result = {"daily": [], "session": [], "totals": {}}
        with self.far({"utcoffset": time.strftime("%z"), "result": result}):
            self.assertEqual(remote.run_remote_ccusage("far"), result)

    def test_other_timezone_is_refused(self):
        other = "+0000" if time.strftime("%z") != "+0000" else "+0100"
        with self.far({"utcoffset": other, "result": {"daily": [], "session": []}}):
            with self.assertRaisesRegex(RuntimeError, "UTC"):
                remote.run_remote_ccusage("far")

    def test_far_errors_come_back_readable(self):
        with self.far({"utcoffset": time.strftime("%z"), "error": "RuntimeError: no npm"}):
            with self.assertRaisesRegex(RuntimeError, "no npm"):
                remote.run_remote_ccusage("far")
        with self.far({}, code=255, stderr="ssh: connect to host far port 22: timed out\n"):
            with self.assertRaisesRegex(RuntimeError, "port 22"):
                remote.run_remote_ccusage("far")


class FetchTests(unittest.TestCase):
    def test_unreachable_host_keeps_its_last_numbers_without_an_error(self):
        local = sections(day("2026-10-19", agent("claude", {"opus": (100, 1.0)})))
        far = sections(day("2026-10-19", agent("codex", {"sol": (40, 0.4)})))

        def runner(args, **kwargs):
            return {"blocks": []} if args[0] == "blocks" else copy.deepcopy(local)

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(data, "state_dir", return_value=Path(tmp)),
            patch.object(data, "pi_roots", return_value=[]),
            patch.object(data, "remote_hosts", return_value=["far"]),
            patch.object(data, "run_ccusage", side_effect=runner),
            patch.object(data, "mirror_claude", return_value=0),
            patch.object(data, "run_remote_ccusage", return_value=far),
        ):
            first = data.fetch_fresh(data.Snapshot())
            self.assertIsNone(first.error)
            self.assertEqual(first.sections["totals"]["totalTokens"], 140)
            self.assertGreater(first.hosts["far"]["at"], 0)
            self.assertIsNone(first.hosts["far"]["error"])

            with (
                patch.object(data, "mirror_claude", side_effect=OSError("asleep")),
                patch.object(data, "run_remote_ccusage", side_effect=TimeoutError("asleep")),
            ):
                second = data.fetch_fresh(first)
            self.assertIsNone(second.error)
            self.assertEqual(second.sections["totals"]["totalTokens"], 140)
            self.assertEqual(second.hosts["far"]["at"], first.hosts["far"]["at"])
            self.assertIn("asleep", second.hosts["far"]["error"])
            self.assertIn("asleep", second.hosts["far"]["mirror_error"])
            cached = data.load_cached()
            self.assertEqual(cached.remote, {"far": far})
            self.assertEqual(cached.hosts, second.hosts)

    def test_host_list_comes_from_the_environment(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BONFIRE_REMOTES", None)
            self.assertEqual(ccusage.remote_hosts(), [])
        with patch.dict(os.environ, {"BONFIRE_REMOTES": " a , b,"}):
            self.assertEqual(ccusage.remote_hosts(), ["a", "b"])
        with patch.dict(os.environ, {"BONFIRE_REMOTES": ""}):
            self.assertEqual(ccusage.remote_hosts(), [])

    def test_ccusage_reads_the_mirror_once_it_exists(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=False),
            patch.object(ccusage, "remote_hosts", return_value=["far"]),
            patch.object(ccusage, "mirror_dir", return_value=Path(tmp) / "far" / "claude"),
        ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertNotIn(str(Path(tmp)), ccusage.ccusage_env().get("CLAUDE_CONFIG_DIR", ""))
            (Path(tmp) / "far" / "claude" / "projects").mkdir(parents=True)
            self.assertIn(
                str(Path(tmp) / "far" / "claude"),
                ccusage.ccusage_env()["CLAUDE_CONFIG_DIR"].split(","),
            )


class HostNoteTests(unittest.TestCase):
    def test_top_bar_names_hosts_that_fell_behind(self):
        now = time.time()
        snap = data.Snapshot(
            hosts={
                "ok": {"at": now, "mirror_at": now, "error": None, "mirror_error": None},
                "asleep": {
                    "at": now - 7200,
                    "mirror_at": now - 3600,
                    "error": "TimeoutError",
                    "mirror_error": "RuntimeError",
                },
                "half": {"at": 0, "mirror_at": now, "error": "RuntimeError: no npm"},
                "never": {"error": "RuntimeError: unreachable", "mirror_error": "RuntimeError"},
            }
        )
        self.assertEqual(
            dict(data.host_notes(snap)),
            {
                "ok": "",
                "asleep": "asleep as of 2h ago",
                "half": "half partly included",
                "never": "never not included",
            },
        )
