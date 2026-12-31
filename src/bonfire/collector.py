"""Single-user Bonfire collector and authenticated loopback API."""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bonfire.activity import ActivityStore
from bonfire.ccusage import stop_owned_processes
from bonfire.paths import state_dir
from bonfire.snapshot import Snapshot, fetch_fresh, load_cached
from bonfire.tailer import Tailer

SCHEMA_VERSION = 1
HEARTBEAT_EXPIRY = 45.0
IDLE_EXIT = 60.0
LIVE_INTERVAL = 2.0
AGGREGATE_INTERVAL = 180.0
# A gap this long between steps means the process was suspended (sleep) or
# stalled, so no client could have renewed its lease in the meantime.
STALL_GAP = 10.0
# How long a new collector waits for a predecessor that is still shutting down.
LOCK_WAIT = 5.0


def source_dir() -> Path:
    """The checkout this collector runs from, or the installed package.

    Clients that can start a collector themselves compare it with their own
    configuration, so two checkouts never fight over one lock.
    """
    package = Path(__file__).resolve().parent
    checkout = package.parents[1]
    return checkout if (checkout / "pyproject.toml").is_file() else package


class UserLock:
    """Process lifetime lock; the OS releases it after a crash."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.file = None

    def acquire(self, wait: float = 0.0) -> bool:
        """Take the lock, retrying for up to `wait` seconds while a previous
        holder finishes shutting down."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + wait
        while not self._try_acquire():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
        return True

    def _try_acquire(self) -> bool:
        try:
            self.file = open(self.path, "a+b")
            # On Windows the holder's byte lock also blocks reads of that byte,
            # so for a loser even this probe raises.
            self.file.seek(0)
            if self.file.read(1) == b"":
                self.file.seek(0)
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if self.file is not None:
                self.file.close()
            self.file = None
            return False

    def close(self) -> None:
        if self.file is None:
            return
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None


def _event_dict(event) -> dict:
    return {
        "id": event.event_id or f"{event.harness}:{event.when.timestamp()}:{event.seen_at}",
        "event_id": event.event_id,
        "when": event.when.timestamp(),
        "harness": event.harness,
        "model": event.model,
        "input": event.input,
        "output": event.output,
        "cache_read": event.cache_read,
        "cache_write": event.cache_write,
        "thinking": event.thinking,
        "seen_at": event.seen_at,
    }


class Collector:
    def __init__(
        self,
        *,
        tailer=None,
        fetcher: Callable | None = None,
        loader: Callable | None = None,
        live_interval=LIVE_INTERVAL,
        aggregate_interval=AGGREGATE_INTERVAL,
        idle_exit=IDLE_EXIT,
    ) -> None:
        self.tailer = tailer if tailer is not None else Tailer()
        self.fetcher = fetcher or fetch_fresh
        self.snapshot_data: Snapshot = (loader or load_cached)()
        self.activity = ActivityStore()
        self.events: deque[dict] = deque(maxlen=400)
        self.quota: dict = {}
        self.started_at = time.time()
        self.last_poll = 0.0
        self.live_error: str | None = None
        self.aggregate_error: str | None = None
        self.aggregate_failures = 0
        self.aggregate_loading = False
        self.live_interval = live_interval
        self.aggregate_interval = aggregate_interval
        self.idle_exit = idle_exit
        self.clients: dict[str, float] = {}
        self.idle_since = self.started_at
        self.last_step = 0.0
        self.next_live = 0.0
        self.next_aggregate = 0.0
        self._refresh_requested = False
        self._aggregate_thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self.stop = threading.Event()

    def heartbeat(self, client_id: str) -> None:
        if not isinstance(client_id, str) or not client_id or len(client_id) > 128:
            raise ValueError("client_id must be a nonempty string of at most 128 characters")
        now = time.time()
        with self._lock:
            self.clients[client_id] = now
            self.idle_since = now

    def release(self, client_id: str) -> None:
        with self._lock:
            self.clients.pop(client_id, None)
            if not self.clients:
                self.idle_since = time.time()

    def refresh(self) -> bool:
        with self._lock:
            already = self.aggregate_loading or self._refresh_requested
            if not already:
                self._refresh_requested = True
            return not already

    def _collect_aggregate(self) -> None:
        try:
            with self._lock:
                previous = self.snapshot_data
            fresh = self.fetcher(previous)
            if not isinstance(fresh, Snapshot):
                raise TypeError("aggregate reader returned no Snapshot")
            with self._lock:
                self.snapshot_data = fresh
                self.aggregate_error = fresh.error
                self.aggregate_failures = self.aggregate_failures + 1 if fresh.error else 0
                delay = (
                    min(30 * (2 ** min(self.aggregate_failures - 1, 3)), self.aggregate_interval)
                    if fresh.error
                    else self.aggregate_interval
                )
                self.next_aggregate = time.time() + delay
        except Exception as exc:
            logging.exception("aggregate collection failed")
            with self._lock:
                self.aggregate_error = f"{type(exc).__name__}: {exc}"[:160]
                self.aggregate_failures += 1
                self.next_aggregate = time.time() + min(
                    30 * (2 ** min(self.aggregate_failures - 1, 3)), self.aggregate_interval
                )
        finally:
            with self._lock:
                self.aggregate_loading = False

    def _poll_live(self) -> None:
        try:
            initial = not self.tailer.primed
            found = self.tailer.poll()
            now = time.time()
            with self._lock:
                self.activity.ingest(found, now, initial=initial)
                self.events.extend(_event_dict(event) for event in found)
                self.quota = dict(self.tailer.quota)
                self.last_poll = now
                self.live_error = self.tailer.live_warning or None
        except Exception as exc:
            logging.exception("live collection failed")
            with self._lock:
                self.live_error = f"{type(exc).__name__}: {exc}"[:160]

    def step(self) -> None:
        now = time.time()
        with self._lock:
            if self.last_step and now - self.last_step > STALL_GAP:
                # Waking from sleep, every lease looks expired and the idle
                # timer looks spent. Give clients a fresh window to renew
                # instead of exiting under them.
                for client_id in self.clients:
                    self.clients[client_id] = now
                self.idle_since = now
            self.last_step = now
        if now >= self.next_live:
            self.next_live = now + self.live_interval
            self._poll_live()
        with self._lock:
            if (
                self._refresh_requested or now >= self.next_aggregate
            ) and not self.aggregate_loading:
                self._refresh_requested = False
                self.aggregate_loading = True
                self._aggregate_thread = threading.Thread(
                    target=self._collect_aggregate, daemon=True
                )
                self._aggregate_thread.start()
            for client_id, last in list(self.clients.items()):
                if now - last > HEARTBEAT_EXPIRY:
                    del self.clients[client_id]
            if self.clients:
                self.idle_since = now
            elif now - self.idle_since >= self.idle_exit:
                self.stop.set()

    def run(self) -> None:
        while not self.stop.is_set():
            self.step()
            self.stop.wait(0.2)
        if self._aggregate_thread and self._aggregate_thread.is_alive():
            stop_owned_processes()
            self._aggregate_thread.join(timeout=3)

    def snapshot(self, *, light: bool = False) -> dict:
        now = time.time()
        with self._lock:
            snap = self.snapshot_data
            roster = {row["harness"]: row for row in self.activity.roster(now)}
            for name in ("codex", "claude"):
                roster.setdefault(
                    name,
                    {
                        "harness": name,
                        "model": "?",
                        "last_at": None,
                        "output_60s": 0,
                        "output_300s": 0,
                        "turns_60s": 0,
                        "turns_300s": 0,
                    },
                )
            for name, row in roster.items():
                row["turns_60s"] = self.activity.turns(now, name, seconds=60)
            series = {name: self.activity.series(name, now) for name in roster}
            series["all"] = [sum(values[i] for name, values in series.items()) for i in range(60)]
            aggregate = {
                "fetched_at": snap.fetched_at,
                "sections_at": snap.sections_at,
                "blocks_at": snap.blocks_at,
                "split_note": snap.split_note,
                "error": self.aggregate_error or snap.error,
                "sections_error": snap.sections_error,
                "blocks_error": snap.blocks_error,
                "hosts": snap.hosts,
                "loading": self.aggregate_loading or self.next_aggregate == 0.0,
            }
            if not light:
                aggregate["sections"] = snap.sections
                aggregate["blocks"] = snap.blocks
            live = {
                "events": list(self.events),
                "roster": sorted(roster.values(), key=lambda r: r["harness"]),
                "series": series,
                "coverage": self.activity.coverage_label(now),
                "coverage_start": self.activity.coverage_start,
                "truncated": self.activity.truncated,
                "last_poll": self.last_poll,
                "error": self.live_error,
                "quota": self.quota,
            }
            sources = {
                "sections": {
                    "status": "error"
                    if snap.sections_error
                    else ("ok" if snap.sections_at else "unobserved"),
                    "updated_at": snap.sections_at,
                    "error": snap.sections_error,
                },
                "blocks": {
                    "status": "error"
                    if snap.blocks_error
                    else ("ok" if snap.blocks_at else "unobserved"),
                    "updated_at": snap.blocks_at,
                    "error": snap.blocks_error,
                },
                "live": {
                    "status": "error"
                    if self.live_error
                    else ("ok" if self.last_poll else "unobserved"),
                    "updated_at": self.last_poll,
                    "error": self.live_error,
                },
                "aggregate": {
                    "status": "error"
                    if self.aggregate_error
                    else ("loading" if aggregate["loading"] else "ok"),
                    "updated_at": snap.fetched_at,
                    "error": self.aggregate_error,
                },
            }
            health = {
                "status": "degraded"
                if self.aggregate_error or self.live_error
                else (
                    "loading"
                    if any(s["status"] == "unobserved" for s in sources.values())
                    else "ok"
                ),
                "pid": os.getpid(),
                "started_at": self.started_at,
                "sources": sources,
                "client_count": len(self.clients),
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now,
            "aggregate": aggregate,
            "live": live,
            "health": health,
        }


def make_handler(collector: Collector, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, status: int, data: dict) -> None:
            payload = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _authorized(self) -> bool:
            if self.headers.get("Authorization") != f"Bearer {token}":
                self._send(401, {"error": "unauthorized"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._authorized():
                return
            try:
                if self.path == "/v1/snapshot":
                    self._send(200, collector.snapshot())
                elif self.path == "/v1/activity":
                    self._send(200, collector.snapshot(light=True))
                elif self.path == "/v1/health":
                    self._send(200, collector.snapshot(light=True)["health"])
                else:
                    self._send(404, {"error": "not found"})
            except Exception:
                # Without a reply, clients would read a live collector as a dead one.
                logging.exception("GET %s failed", self.path)
                self._send(500, {"error": "internal error"})

        def do_POST(self) -> None:
            if not self._authorized():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 4096 or length < 0:
                    raise ValueError("body too large")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be an object")
                if self.path == "/v1/heartbeat":
                    client_id = body.get("client_id")
                    if not isinstance(client_id, str) or not client_id or len(client_id) > 128:
                        raise ValueError(
                            "client_id must be a nonempty string of at most 128 characters"
                        )
                    collector.heartbeat(client_id)
                    self._send(200, {"ok": True})
                elif self.path == "/v1/release":
                    client_id = body.get("client_id")
                    if not isinstance(client_id, str) or not client_id or len(client_id) > 128:
                        raise ValueError(
                            "client_id must be a nonempty string of at most 128 characters"
                        )
                    collector.release(client_id)
                    self._send(200, {"ok": True})
                elif self.path == "/v1/refresh":
                    self._send(202, {"queued": collector.refresh()})
                else:
                    self._send(404, {"error": "not found"})
            except (ValueError, TypeError) as exc:
                self._send(400, {"error": str(exc)})

    return Handler


def _replace(source: Path, target: Path) -> None:
    # Windows refuses to replace a file another process has open, and clients
    # read runtime.json every 100 ms while they wait for a collector to start.
    for attempt in range(20):
        try:
            source.replace(target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def serve(*, directory: Path | None = None, collector: Collector | None = None) -> int:
    directory = directory or state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lock = UserLock(directory / "collector.lock")
    if not lock.acquire(wait=LOCK_WAIT):
        logging.info("collector %s: another collector holds the lock", os.getpid())
        return 0
    service = collector or Collector()
    token = secrets.token_urlsafe(32)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, token))
    server.daemon_threads = True
    source = str(source_dir())
    info = {
        "schema_version": SCHEMA_VERSION,
        "pid": os.getpid(),
        "port": server.server_port,
        "token": token,
        "started_at": service.started_at,
        "source_dir": source,
    }
    runtime = directory / "runtime.json"
    tmp = directory / f"runtime.{os.getpid()}.tmp"
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        http_thread.start()
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.chmod(tmp, 0o600)
        _replace(tmp, runtime)
        logging.info("collector %s serving %s on port %s", os.getpid(), source, server.server_port)
        service.run()
        return 0
    finally:
        # shutdown() waits for serve_forever() and deadlocks if it never started.
        if http_thread.is_alive():
            server.shutdown()
        server.server_close()
        tmp.unlink(missing_ok=True)
        stop_owned_processes()
        try:
            existing = json.loads(runtime.read_text(encoding="utf-8"))
            if existing.get("token") == token:
                runtime.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        lock.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-dir", type=Path)
    args = parser.parse_args()
    directory = args.runtime_dir or state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    logger.addHandler(
        RotatingFileHandler(
            directory / "collector.log", maxBytes=500_000, backupCount=2, encoding="utf-8"
        )
    )
    try:
        return serve(directory=directory)
    except Exception:
        # stdout and stderr go nowhere when a client starts the collector.
        logging.exception("collector %s failed", os.getpid())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
