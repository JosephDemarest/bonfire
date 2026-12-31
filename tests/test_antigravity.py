"""SQLite response fixtures for Antigravity Desktop and AGY CLI."""

import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from bonfire.activity import ActivityStore
from bonfire.antigravity import AntigravityWatcher
from bonfire.panels import Ticker
from bonfire.tailer import Tailer, TickEvent
from bonfire.widgets import ActivityChart, HarnessRoster, ResponseFeed


def vi(value: int) -> bytes:
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def number(field: int, value: int) -> bytes:
    return vi(field << 3) + vi(value)


def blob(field: int, value: bytes) -> bytes:
    return vi((field << 3) | 2) + vi(len(value)) + value


def stamp(when: int) -> bytes:
    return number(1, when)


def usage(model_id: int, identity: str, inp: int, visible: int, reasoning: int) -> bytes:
    return (
        number(1, model_id)
        + number(2, inp)
        + number(3, visible + reasoning)
        + number(9, reasoning)
        + number(10, visible)
        + blob(11, identity.encode())
    )


def generation(
    when: int, model_id: int, identity: str, inp: int, visible: int, reasoning: int
) -> bytes:
    info = blob(4, stamp(when))
    chat = (
        number(3, model_id)
        + blob(4, usage(model_id, identity, inp, visible, reasoning))
        + blob(9, info)
    )
    return blob(1, chat)


def step(when: int, model_id: int, identity: str, inp: int, visible: int, reasoning: int) -> bytes:
    return (
        blob(8, stamp(when))
        + blob(9, usage(model_id, identity, inp, visible, reasoning))
        + blob(24, number(1, model_id))
    )


def database(root: Path, name: str, gen: bytes, st: bytes) -> Path:
    folder = root / "conversations"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB NOT NULL)")
        db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (gen,))
        db.execute("INSERT INTO steps VALUES (0, ?)", (st,))
    return path


async def test_response_reaches_overview_and_ticker(make_app):
    app = make_app(motion="off")
    async with app.run_test(size=(100, 30)) as pilot:
        row = TickEvent(
            when=datetime.now(UTC).astimezone(),
            harness="antigravity",
            model="gemini-3.8-flash-high",
            input=18746,
            output=144,
            thinking=134,
            event_id="antigravity:response:desktop-test",
        )
        app._deliver_ticks([row], {}, initial=False)
        await pilot.pause(0.02)
        assert app.activity.output_rate(time.time(), "antigravity") == 144
        for widget in (HarnessRoster, ResponseFeed, ActivityChart):
            assert "antigravity" in str(app.query_one(widget).render())
        assert len(app.query_one("#ticker", Ticker).events) == 1


class AntigravityActivityTests(unittest.TestCase):
    def test_desktop_and_cli_each_appear_once_with_reasoning_subset(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            now = int(time.time())
            desktop = base / "antigravity"
            cli = base / "antigravity-cli"
            database(
                desktop,
                "desktop",
                generation(now - 5, 1318, "desktop-response", 100, 10, 30),
                step(now - 5, 1318, "desktop-response", 100, 10, 30),
            )
            database(
                cli,
                "cli",
                generation(now - 4, 1298, "cli-response", 200, 20, 40),
                step(now - 4, 1298, "cli-response", 200, 20, 40),
            )
            tailer = Tailer(antigravity_roots=[desktop, cli])
            tailer.sources = []
            rows = tailer.poll()
            self.assertEqual(len(rows), 2)  # step + generation are one response
            self.assertEqual([row.harness for row in rows], ["antigravity"] * 2)
            self.assertEqual(
                [row.model for row in rows], ["gemini-3.8-flash-high", "gemini-3.7-flash-high"]
            )
            self.assertEqual(
                [(r.input, r.output, r.thinking) for r in rows], [(100, 40, 30), (200, 60, 40)]
            )
            store = ActivityStore(started_at=now)
            self.assertEqual(store.ingest(rows, time.time(), initial=True), [])
            self.assertEqual(store.output_rate(time.time()), 100)
            self.assertEqual(tailer.poll(), [])

    def test_wal_updates_new_rows_without_replaying_the_first(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "antigravity-cli"
            now = int(time.time())
            path = database(
                root,
                "live",
                generation(now - 10, 1298, "first", 50, 5, 0),
                step(now - 10, 1298, "first", 50, 5, 0),
            )
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(
                    "INSERT INTO steps VALUES (1, ?)", (step(now - 1, 1318, "second", 70, 7, 3),)
                )
            watcher = AntigravityWatcher([root])
            self.assertEqual(len(watcher.poll(initial=True)), 2)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("INSERT INTO steps VALUES (2, ?)", (step(now, 1318, "third", 80, 8, 2),))
            rows = watcher.poll()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].usage.output, 10)
            self.assertEqual(watcher.poll(), [])

    def test_old_backfill_is_skipped_and_new_response_is_seen(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "antigravity"
            now = int(time.time())
            path = database(
                root,
                "old",
                generation(now - 9000, 1298, "old", 40, 4, 0),
                step(now - 9000, 1298, "old", 40, 4, 0),
            )
            watcher = AntigravityWatcher([root])
            self.assertEqual(watcher.poll(initial=True), [])
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO steps VALUES (1, ?)", (step(now, 1318, "new", 80, 8, 2),))
            rows = watcher.poll()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].usage.output, 10)

    def test_unreadable_metadata_reports_error_and_retries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "antigravity-cli"
            now = int(time.time())
            path = database(root, "recover", b"\xff", b"")
            watcher = AntigravityWatcher([root])
            self.assertEqual(watcher.poll(initial=True), [])
            self.assertIn("ValueError", watcher.last_error)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(
                    "UPDATE gen_metadata SET data = ? WHERE idx = 0",
                    (generation(now, 1298, "recovered", 60, 6, 0),),
                )
            rows = watcher.poll()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].usage.output, 6)
            self.assertEqual(watcher.last_error, "")
