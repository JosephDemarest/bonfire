"""Bonfire's local collector client and race-safe startup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from bonfire.paths import state_dir

# The collector is on loopback; a configured HTTP proxy must never see it.
_DIRECT_HTTP = build_opener(ProxyHandler({}))


def _read_runtime(directory: Path) -> dict | None:
    try:
        raw = json.loads((directory / "runtime.json").read_text(encoding="utf-8"))
        if (
            raw.get("schema_version") != 1
            or not isinstance(raw.get("port"), int)
            or not 0 < raw["port"] < 65536
            or not isinstance(raw.get("token"), str)
            or len(raw["token"]) < 32
        ):
            return None
        return raw
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _request(info: dict, path: str, body: dict | None = None, timeout: float = 3.0) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = Request(
        f"http://127.0.0.1:{info['port']}{path}",
        data=data,
        headers={"Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"},
        method="GET" if data is None else "POST",
    )
    with _DIRECT_HTTP.open(req, timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("collector response is not an object")
    return result


def discover(directory: Path | None = None) -> dict | None:
    info = _read_runtime(directory or state_dir())
    if info is None:
        return None
    try:
        health = _request(info, "/v1/health", timeout=0.5)
        if health.get("pid") != info.get("pid"):
            return None
        return info
    except (OSError, HTTPError, URLError, ValueError, TimeoutError):
        return None


def ensure_running(directory: Path | None = None, timeout: float = 12.0) -> dict:
    directory = directory or state_dir()
    info = discover(directory)
    if info is not None:
        return info
    directory.mkdir(parents=True, exist_ok=True)
    # Windows venv python.exe is a redirector: terminating its PID can leave
    # the real interpreter holding the collector lock. The collector is stdlib
    # only, so launch the base interpreter directly and show it this package.
    executable = getattr(sys, "_base_executable", None) or sys.executable
    package_root = str(Path(__file__).resolve().parents[1])
    inherited = os.environ.get("PYTHONPATH")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in (package_root, inherited) if p))
    subprocess.Popen(
        [executable, "-m", "bonfire.collector", "--runtime-dir", str(directory)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # The collector outlives this terminal when another client holds a lease,
        # so Ctrl+C here must not reach it.
        start_new_session=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        cwd=str(directory),
        env=env,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = discover(directory)
        if info is not None:
            return info
        time.sleep(0.1)
    raise TimeoutError(f"Bonfire collector did not start; see {directory / 'collector.log'}")


class CollectorClient:
    """One long-lived client lease, suitable for the TUI's worker thread."""

    def __init__(self, client_id: str | None = None, *, directory: Path | None = None) -> None:
        self.client_id = client_id or f"terminal-{os.getpid()}-{uuid.uuid4().hex}"
        self.directory = directory or state_dir()
        self.info: dict | None = None
        self._closed = threading.Event()
        self._pulse: threading.Thread | None = None
        self._lock = threading.RLock()
        self._snapshot_cache: dict | None = None
        self._aggregate_key: tuple | None = None

    def _ensure(self) -> dict:
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("collector client is closed")
            if self.info is None:
                self.info = ensure_running(self.directory)
            return self.info

    def _call(self, path: str, body: dict | None = None) -> dict:
        # Serialize the entire HTTP request with close(). An in-flight
        # heartbeat must finish before the release request is sent.
        with self._lock:
            info = self._ensure()
            try:
                return _request(info, path, body)
            except HTTPError as exc:
                if exc.code == 404:
                    raise
                self.info = None
                info = self._ensure()
                return _request(info, path, body)
            except (OSError, URLError, ValueError, TimeoutError):
                self.info = None
                info = self._ensure()
                return _request(info, path, body)

    def _heartbeat(self) -> None:
        self._call("/v1/heartbeat", {"client_id": self.client_id})

    def _loop(self) -> None:
        while not self._closed.wait(15.0):
            try:
                self._heartbeat()
            except Exception:
                # The next lease or foreground call will restart a failed service.
                pass

    def _start_pulse(self) -> None:
        with self._lock:
            if self._pulse is None:
                self._pulse = threading.Thread(target=self._loop, daemon=True)
                self._pulse.start()

    def snapshot(self) -> dict:
        self._heartbeat()
        self._start_pulse()
        with self._lock:
            try:
                light = self._call("/v1/activity")
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                # A collector started before this client update can still
                # serve full snapshots until its existing leases expire.
                return self._call("/v1/snapshot")
            aggregate = light["aggregate"]
            info = self._ensure()
            key = (
                info["port"],
                info["token"],
                light["health"]["pid"],
                *(
                    aggregate.get(name)
                    for name in ("sections_at", "blocks_at", "fetched_at", "error")
                ),
            )
            if self._snapshot_cache is None or key != self._aggregate_key:
                full = self._call("/v1/snapshot")
                full_aggregate = full["aggregate"]
                info = self._ensure()
                self._aggregate_key = (
                    info["port"],
                    info["token"],
                    full["health"]["pid"],
                    *(
                        full_aggregate.get(name)
                        for name in ("sections_at", "blocks_at", "fetched_at", "error")
                    ),
                )
                self._snapshot_cache = full
                return full
            merged = {**light, "aggregate": {**self._snapshot_cache["aggregate"], **aggregate}}
            self._snapshot_cache = merged
            return merged

    def refresh(self) -> dict:
        self._heartbeat()
        self._start_pulse()
        return self._call("/v1/refresh", {})

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            info = self.info
            self.info = None
            if info is not None:
                try:
                    _request(info, "/v1/release", {"client_id": self.client_id}, timeout=1.0)
                except (OSError, HTTPError, URLError, ValueError, TimeoutError):
                    pass

    def __enter__(self) -> CollectorClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
