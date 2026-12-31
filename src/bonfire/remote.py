"""Usage from other machines over SSH: a log mirror and a far ccusage pass."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from bonfire.ccusage import (
    CCUSAGE_PIN,
    PRICING_CONFIG,
    SECTIONS,
    kill_tree,
    mirror_dir,
    release_child,
    spawn_child,
)
from bonfire.formatting import compact

# Other machines whose usage counts too, reached over SSH. Their Claude logs
# are mirrored here; everything else is summed there.
REMOTE_HELPER = Path(__file__).with_name("remote_helper.py")
SSH_CONNECT_TIMEOUT = 5
MIRROR_TIMEOUT = 120.0
REMOTE_TIMEOUT = 90.0


def _remote_argv(host: str, args: Sequence[str]) -> list[str]:
    """ssh argv that runs remote_helper.py on host, its source sent inline.

    The source travels as a base64 argument, so no quoting can mangle it and
    nothing has to be installed or kept in step on the far side.
    """
    code = base64.b64encode(REMOTE_HELPER.read_bytes()).decode("ascii")
    command = " ".join(
        [
            "python3",
            "-c",
            "'import base64,sys; exec(base64.b64decode(sys.argv.pop(1)))'",
            code,
            *(shlex.quote(a) for a in args),
        ]
    )
    return [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
        host,
        command,
    ]


def _far_error(host: str, proc: subprocess.Popen, stderr: bytes) -> str:
    lines = stderr.decode("utf-8", errors="replace").strip().splitlines()
    return f"{host}: exit {proc.returncode}: {lines[-1] if lines else 'no output'}"[:160]


def _mirror_target(root: Path, rel: str) -> Path:
    """The local path for a mirrored file, refusing anything outside root."""
    parts = PurePosixPath(rel).parts
    if (
        not rel.endswith(".jsonl")
        or rel.startswith("/")
        or any(p in ("", ".", "..") or ":" in p or "\\" in p for p in parts)
    ):
        raise ValueError(f"refusing mirror path {rel!r}")
    return root.joinpath(*parts)


def mirror_claude(host: str, timeout: float = MIRROR_TIMEOUT) -> int:
    """Bring this machine's copy of host's Claude logs up to date.

    Session logs only grow, so after the first copy only appended bytes cross
    the wire. ccusage reads the copy beside the local logs and de-duplicates
    by message, which is what makes a copy better than adding up the host's
    own totals: Claude's desktop app keeps a local copy of every session it
    runs over SSH, and every message in those is also in the host's logs.
    Returns the number of bytes copied.

    A transfer cut short keeps every whole chunk that landed, and the next
    call carries on from there.
    """
    root = mirror_dir(host) / "projects"
    # Folders appear with the first file, so a host never reached leaves none.
    have = {p.relative_to(root).as_posix(): p.stat().st_size for p in root.rglob("*.jsonl")}
    proc = spawn_child(
        _remote_argv(host, ["mirror"]),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    timer = threading.Timer(timeout, kill_tree, args=(proc,))
    timer.start()
    copied, finished = 0, False
    current: Path | None = None
    handle = None
    try:
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write(json.dumps(have).encode())
            proc.stdin.close()
        except OSError:
            pass  # the far side quit before reading; its stderr says why
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            head = json.loads(line)
            if head.get("end"):
                finished = True
                break
            target = _mirror_target(root, head["path"])
            offset, length = int(head["offset"]), int(head["length"])
            chunk = proc.stdout.read(length)
            if len(chunk) != length:
                break
            if handle is None or target != current:
                if handle:
                    handle.close()
                target.parent.mkdir(parents=True, exist_ok=True)
                handle = open(target, "wb" if offset == 0 else "r+b")
                current = target
            if offset > handle.seek(0, os.SEEK_END):
                raise RuntimeError(f"{host}: gap in {head['path']} at {offset}")
            handle.seek(offset)
            handle.write(chunk)
            copied += length
    finally:
        timer.cancel()
        if handle:
            handle.close()
        release_child(proc)
        stderr = proc.stderr.read() if proc.stderr and not finished else b""
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
    if not finished:
        raise RuntimeError(
            _far_error(host, proc, stderr)
            if stderr
            else f"{host}: mirror cut short after {compact(copied)}B"
        )
    return copied


def run_remote_ccusage(host: str, timeout: float = REMOTE_TIMEOUT) -> dict:
    """The pinned ccusage on host over everything but Claude, as sections JSON."""
    proc = spawn_child(
        _remote_argv(host, ["ccusage", CCUSAGE_PIN, SECTIONS]),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = proc.communicate(PRICING_CONFIG.read_bytes(), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"{host}: no answer after {timeout:g}s") from exc
    finally:
        release_child(proc)
    if proc.returncode != 0:
        raise RuntimeError(_far_error(host, proc, stderr))
    envelope = json.loads(stdout)
    if envelope.get("error"):
        raise RuntimeError(f"{host}: {envelope['error']}"[:160])
    here = time.strftime("%z")
    if envelope.get("utcoffset") != here:
        # ccusage cuts days in the local zone; mixing zones would misfile them.
        raise RuntimeError(f"{host} is on UTC{envelope.get('utcoffset')}, this machine UTC{here}")
    result = envelope.get("result")
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("daily"), list)
        or not isinstance(result.get("session"), list)
    ):
        raise ValueError(f"{host}: invalid sections JSON")
    return result
