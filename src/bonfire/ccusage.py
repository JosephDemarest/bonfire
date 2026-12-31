"""Locate, configure and run the pinned ccusage.

ccusage stays an unmodified dependency behind its ``--json`` interface. This
module decides which binary runs, which session directories it sees, and makes
sure no child process outlives the collector. Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from bonfire.paths import state_dir

CCUSAGE_PIN = "20.0.26"
PRICING_CONFIG = Path(__file__).with_name("pricing-overrides.json")

# `weekly` and `monthly` are derivable from `daily` and nothing reads them;
# asking for them cost ~140 KB of JSON per refresh for no view.
SECTIONS = "daily,session"

# A refresh runs one ccusage process per pass. Three at a time keeps it quick
# without handing the machine over to it.
MAX_PARALLEL = 3
# One pass over a long history can take most of a minute on a busy machine.
CCUSAGE_TIMEOUT = 120.0
_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_children: set[subprocess.Popen] = set()
_children_lock = threading.Lock()
_shutdown = threading.Event()


# -- configuration ---------------------------------------------------------


def archive_dir() -> Path | None:
    """Optional directory of older logs to count, from ``BONFIRE_ARCHIVE``.

    It may hold ``claude/`` and ``codex/`` trees shaped like ``~/.claude`` and
    ``~/.codex``. Mirrors of remote hosts are kept there too when it is set.
    """
    raw = os.environ.get("BONFIRE_ARCHIVE", "").strip()
    return Path(raw).expanduser() if raw else None


def remote_hosts() -> list[str]:
    """SSH hosts whose usage counts too: ``BONFIRE_REMOTES``, comma-separated.

    Unset or empty counts this machine alone.
    """
    raw = os.environ.get("BONFIRE_REMOTES", "")
    return [h.strip() for h in raw.split(",") if h.strip()]


def mirror_dir(host: str) -> Path:
    """Where host's Claude logs are copied: a CLAUDE_CONFIG_DIR-shaped tree.

    It is never pruned, so it outlives the host's own 30-day log cleanup.
    """
    return (archive_dir() or state_dir()) / "hosts" / host / "claude"


def pi_roots() -> list[tuple[str, Path]]:
    """Every pi-agent session tree on this machine, each under its own name.

    ccusage has one adapter - and so one agent name, `pi` - for the whole
    family, so pointing it at the parent collapses pi, omp and ompx into a
    single row. Naming each tree separately is what lets them be told apart.

    Profiles are globbed rather than listed so a new one cannot quietly land
    in a tree nothing scans.
    """
    home = Path.home()
    roots = [("pi", home / ".pi/agent"), ("omp", home / ".omp/agent")]
    for profile in sorted((home / ".omp/profiles").glob("*")):
        label = "ompx" if profile.name == "codex" else f"omp:{profile.name}"
        roots.append((label, profile / "agent"))
    return [(label, path) for label, path in roots if path.is_dir()]


# -- environments ----------------------------------------------------------


def ccusage_env() -> dict[str, str]:
    """Environment that widens ccusage to every harness on this machine.

    Live directories, the optional archive, the whole pi-agent family and the
    mirror of each remote host's Claude logs. The pi family arrives as a single
    `pi` agent here; splitting it apart is what the sub-passes in fetch_fresh
    are for. Paths that do not exist are dropped, and anything already set in
    the environment wins.
    """
    env = dict(os.environ)
    home, archive = Path.home(), archive_dir()

    def join(*paths: Path | None) -> str:
        return ",".join(str(p) for p in paths if p is not None and p.exists())

    mirrors = [mirror_dir(host) for host in remote_hosts()]
    for var, value in (
        ("CLAUDE_CONFIG_DIR", join(home / ".claude", archive and archive / "claude", *mirrors)),
        ("CODEX_HOME", join(home / ".codex", archive and archive / "codex")),
        ("PI_AGENT_DIR", join(home / ".pi", home / ".omp")),
    ):
        if value and var not in os.environ:
            env[var] = value
    return env


def sub_env(root: Path) -> dict[str, str]:
    """Environment for one pi-family sub-pass: that tree and nothing else.

    Claude and Codex are pointed at empty directories because a sub-pass drops
    their rows anyway, and parsing them is most of what a full pass costs.
    Unlike ccusage_env this overrides what is already set: a sub-pass that
    inherited the real directories would still be correct, only slow.
    """
    stub = state_dir() / "empty"
    (stub / "claude" / "projects").mkdir(parents=True, exist_ok=True)
    (stub / "codex" / "sessions").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["CLAUDE_CONFIG_DIR"] = str(stub / "claude")
    env["CODEX_HOME"] = str(stub / "codex")
    env["PI_AGENT_DIR"] = str(root)
    # Only the main pass needs Antigravity; avoid redundant database reads.
    env["ANTIGRAVITY_DATA_DIR"] = str(stub)
    return env


# -- running ---------------------------------------------------------------


def _platform_tag() -> str:
    system = {"win32": "win32", "darwin": "darwin"}.get(sys.platform, "linux")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    return f"{system}-{arch}"


def resolve_ccusage() -> list[str]:
    """Return the argv prefix that runs the pinned ccusage.

    ``BONFIRE_CCUSAGE`` names a binary outright. Otherwise the native binary in
    bun's install cache is preferred, since it skips the JavaScript launcher,
    then bun, then npx. Never runs `npm view`: the version is pinned, and that
    probe alone costs about a second per call.
    """
    override = os.environ.get("BONFIRE_CCUSAGE", "").strip()
    if override:
        return [override]

    exe = "ccusage.exe" if sys.platform == "win32" else "ccusage"
    native = (
        Path.home()
        / ".bun/install/cache/@ccusage"
        / f"ccusage-{_platform_tag()}@{CCUSAGE_PIN}@@@1/bin"
        / exe
    )
    if native.exists():
        return [str(native)]

    # A collector started by a GUI app may not inherit the shell's PATH.
    bun = shutil.which("bun") or shutil.which("bun", path=str(Path.home() / ".bun/bin"))
    if bun:
        return [bun, "x", f"ccusage@{CCUSAGE_PIN}"]
    return [shutil.which("npx") or "npx", "--yes", f"ccusage@{CCUSAGE_PIN}"]


def spawn_child(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """Start a child that shutdown will stop; hand it to release_child when done."""
    with _children_lock:
        if _shutdown.is_set():
            raise RuntimeError("ccusage collection stopped")
        # Its own session on POSIX, so kill_tree can signal the whole group.
        proc = subprocess.Popen(argv, creationflags=_NO_WINDOW, start_new_session=True, **kwargs)
        _children.add(proc)
    return proc


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill a child and everything it launched.

    bun, npx and a Windows venv's python.exe are launchers. Killing only the
    launcher orphans the real program, which keeps running and keeps our end of
    its output pipe open.
    """
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()


def release_child(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        kill_tree(proc)
        proc.wait()
    with _children_lock:
        _children.discard(proc)


def stop_owned_processes() -> None:
    """Terminate subprocesses started by this collector at shutdown."""
    with _children_lock:
        _shutdown.set()
        children = list(_children)
    for child in children:
        kill_tree(child)
    for child in children:
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=2)


def run_ccusage(
    args: list[str], timeout: float = CCUSAGE_TIMEOUT, env: dict[str, str] | None = None
) -> dict[str, Any]:
    argv = [*resolve_ccusage(), *args, "--json", "--offline", "--config", str(PRICING_CONFIG)]
    proc = spawn_child(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env or ccusage_env(),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        kill_tree(proc)
        # Bounded: a survivor holding the pipe must not hang the collector.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=2)
        raise TimeoutError(f"ccusage timed out after {timeout:g}s") from exc
    finally:
        release_child(proc)
    if proc.returncode != 0:
        reason = stderr.strip().splitlines()[-1:] or ["no error text"]
        raise RuntimeError(f"ccusage exited {proc.returncode}: {reason[0][:200]}")
    text = stdout.lstrip("\ufeff").strip()
    start = text.find("{")
    if start < 0:
        raise RuntimeError("ccusage produced no JSON")
    result = json.loads(text[start:])
    if not isinstance(result, dict):
        raise ValueError("ccusage JSON root must be an object")
    return result
