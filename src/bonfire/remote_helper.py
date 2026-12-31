"""Bonfire's half of a refresh that runs on another machine.

collector_data sends this file's source over SSH on every call, so nothing of
Bonfire's is installed there beyond the pinned ccusage binary. Standard library
only: any python3 will do. The first argument picks the job.

  mirror [root]        Claude session logs that grew since the manifest on
                       stdin ({relative path: bytes already copied}), as framed
                       chunks: a JSON header line, then exactly that many bytes.
  ccusage PIN SECTIONS The pinned ccusage over everything except Claude, which
                       the mirror covers. The pricing config arrives on stdin.
                       Prints one JSON envelope.
"""

import json
import os
import platform
import subprocess
import sys
import time

CHUNK = 1 << 20
BASE = os.path.expanduser("~/.local/share/bonfire")
PLATFORMS = {
    ("Linux", "x86_64"): "linux-x64",
    ("Linux", "aarch64"): "linux-arm64",
    ("Darwin", "x86_64"): "darwin-x64",
    ("Darwin", "arm64"): "darwin-arm64",
}


def mirror(root):
    have = json.loads(sys.stdin.buffer.read() or b"{}")
    out = sys.stdout.buffer
    sent = 0
    for dirpath, dirnames, files in os.walk(root):
        dirnames.sort()
        for name in sorted(files):
            if not name.endswith(".jsonl"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                size = os.path.getsize(full)
                stream = open(full, "rb")
            except OSError:
                continue  # removed between listing and opening
            with stream:
                offset = have.get(rel, 0)
                if size == offset:
                    continue
                if size < offset:
                    offset = 0  # rewritten shorter: send it whole
                stream.seek(offset)
                # Each chunk carries its own header, so a file that shrinks
                # mid-read just ends early instead of breaking the framing.
                while offset < size:
                    data = stream.read(min(CHUNK, size - offset))
                    if not data:
                        break
                    out.write(
                        json.dumps({"path": rel, "offset": offset, "length": len(data)}).encode()
                        + b"\n"
                    )
                    out.write(data)
                    offset += len(data)
                    sent += len(data)
    out.write(json.dumps({"end": True, "bytes": sent}).encode() + b"\n")
    out.flush()


def ccusage(pin, sections):
    plat = PLATFORMS.get((platform.system(), platform.machine()))
    if not plat:
        raise RuntimeError(f"no ccusage build for {platform.system()} {platform.machine()}")
    prefix = os.path.join(BASE, f"ccusage-{pin}")
    exe = os.path.join(prefix, "node_modules", "@ccusage", f"ccusage-{plat}", "bin", "ccusage")
    if not os.path.exists(exe):
        subprocess.run(
            [
                "npm",
                "install",
                "--no-save",
                "--no-audit",
                "--no-fund",
                "--prefix",
                prefix,
                f"@ccusage/ccusage-{plat}@{pin}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=180,
        )
    if not os.access(exe, os.X_OK):
        os.chmod(exe, 0o755)  # npm leaves a platform package's binary unmarked

    config = os.path.join(BASE, "pricing-overrides.json")
    tmp = config + ".tmp"
    with open(tmp, "wb") as f:
        f.write(sys.stdin.buffer.read())
    os.replace(tmp, config)

    empty = os.path.join(BASE, "empty", "claude")
    os.makedirs(os.path.join(empty, "projects"), exist_ok=True)
    env = dict(os.environ, CLAUDE_CONFIG_DIR=empty)
    proc = subprocess.run(
        [
            exe,
            "daily",
            "--by-agent",
            "--sections",
            sections,
            "--json",
            "--offline",
            "--config",
            config,
        ],
        env=env,
        capture_output=True,
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"ccusage exited {proc.returncode}: {proc.stderr.decode(errors='replace')[-200:]}"
        )
    text = proc.stdout.decode("utf-8", errors="replace").lstrip("﻿")
    start = text.find("{")
    if start < 0:
        raise RuntimeError("ccusage produced no JSON")
    return json.loads(text[start:])


def main(argv):
    job = argv[1] if len(argv) > 1 else ""
    if job == "mirror":
        mirror(argv[2] if len(argv) > 2 else os.path.expanduser("~/.claude/projects"))
        return
    if job == "ccusage":
        # The offset lets the caller refuse day buckets cut in another zone.
        envelope = {"utcoffset": time.strftime("%z")}
        try:
            envelope["result"] = ccusage(argv[2], argv[3])
        except Exception as exc:
            envelope["error"] = f"{type(exc).__name__}: {exc}"[:300]
        sys.stdout.write(json.dumps(envelope))
        return
    raise SystemExit(f"unknown job {job!r}")


if __name__ == "__main__":
    main(sys.argv)
