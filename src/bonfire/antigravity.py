"""Bounded, read-only Antigravity response watcher for Bonfire's live feed.

The aggregate report remains ccusage's. This decodes only the token-bearing
SQLite metadata needed for response activity, following ccusage 20.0.24's
Antigravity adapter schema. It does not extract or retain conversation text.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOTS = (
    ".gemini/antigravity",
    ".gemini/antigravity-cli",
    ".gemini/antigravity-ide",
    ".gemini/antigravity-backup",
    ".config/antigravity",
)
MODEL_IDS = {
    246: "gemini-2.5-pro",
    312: "gemini-2.5-flash",
    313: "gemini-2.5-flash-thinking",
    329: "gemini-2.5-flash-thinking",
    330: "gemini-2.5-flash-lite",
    1318: "gemini-3.8-flash-high",
    1319: "gemini-3.8-flash-medium",
    1320: "gemini-3.8-flash-low",
    1298: "gemini-3.7-flash-high",
    1299: "gemini-3.7-flash-medium",
    1300: "gemini-3.7-flash-low",
    1071: "gemini-3.6-flash-high",
    1072: "gemini-3.6-flash-medium",
    1073: "gemini-3.6-flash-low",
}
MAX_PROTO = 8 * 1024 * 1024


@dataclass
class Usage:
    input: int
    output: int
    cache_read: int
    cache_write: int
    thinking: int
    model_id: int | None
    identities: tuple[str, ...]


@dataclass
class Response:
    when: float
    model: str
    usage: Usage
    identities: tuple[str, ...]
    fallback_id: str


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise ValueError("truncated protobuf varint")
        byte = data[pos]
        pos += 1
        if shift == 63 and byte & 0x7F > 1:
            raise ValueError("protobuf varint overflow")
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
    raise ValueError("protobuf varint overflow")


def _fields(data: bytes) -> list[tuple[int, int, int | bytes]]:
    if len(data) > MAX_PROTO:
        raise ValueError("oversized Antigravity metadata")
    out = []
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        number, wire = tag >> 3, tag & 7
        if number == 0:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire in (1, 5):
            width = 8 if wire == 1 else 4
            if pos + width > len(data):
                raise ValueError("truncated protobuf fixed field")
            value, pos = 0, pos + width
        elif wire == 2:
            size, pos = _varint(data, pos)
            if size > len(data) - pos:
                raise ValueError("truncated protobuf bytes field")
            value = data[pos : pos + size]
            pos += size
        else:
            raise ValueError("unsupported protobuf wire type")
        out.append((number, wire, value))
    return out


def _bytes(fields: list, number: int) -> bytes | None:
    return next((value for n, wire, value in fields if n == number and wire == 2), None)


def _bytes_all(fields: list, number: int) -> list[bytes]:
    return [value for n, wire, value in fields if n == number and wire == 2]


def _int(fields: list, number: int) -> int | None:
    return next((value for n, wire, value in reversed(fields) if n == number and wire == 0), None)


def _text(fields: list, number: int) -> str | None:
    for value in reversed(_bytes_all(fields, number)):
        try:
            decoded = value.decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if decoded:
            return decoded
    return None


def _nested(fields: list, number: int) -> list:
    value = _bytes(fields, number)
    return _fields(value) if value is not None else []


def _timestamp(blob: bytes | None) -> float | None:
    if blob is None:
        return None
    fields = _fields(blob)
    seconds = _int(fields, 1)
    if not seconds:
        return None
    return seconds + min(_int(fields, 2) or 0, 999_999_999) / 1_000_000_000


def _usage(blob: bytes | None) -> Usage | None:
    if blob is None:
        return None
    fields = _fields(blob)
    inp = _int(fields, 2) or 0
    total = _int(fields, 3) or 0
    write = _int(fields, 4) or 0
    read = _int(fields, 5) or 0
    reasoning = _int(fields, 9) or 0
    visible = _int(fields, 10) or 0
    if not any((inp, total, write, read, reasoning, visible)):
        return None
    total = max(total, visible + reasoning)
    output = max(visible, total - reasoning)
    thinking = max(reasoning, total - output)
    identities = tuple(
        f"{prefix}:{value}"
        for number, prefix in ((11, "response"), (12, "provider"), (7, "message"))
        if (value := _text(fields, number))
    )
    return Usage(inp, total, read, write, thinking, _int(fields, 1), identities)


def _model(raw: str | None, model_id: int | None) -> str:
    if model_id in MODEL_IDS:
        return MODEL_IDS[model_id]
    if model_id and model_id >= 1000:
        return f"model_placeholder_m{model_id - 1000}"
    if raw:
        lower = raw.strip().lower()
        for version in ("3.8", "3.7", "3.6"):
            for effort in ("high", "medium", "low"):
                if lower == f"gemini {version} flash ({effort})":
                    return f"gemini-{version}-flash-{effort}"
        if lower.startswith(("gemini ", "claude ", "gpt ")):
            return lower.replace(" ", "-")
        return raw.strip()
    return f"antigravity-model-{model_id}" if model_id else "gemini-internal-model"


def _response(
    usage: Usage | None, when: float | None, model: str, fallback: str, default_when: float
) -> Response | None:
    if usage is None:
        return None
    return Response(
        when if when is not None else default_when,
        _model(None, usage.model_id) if usage.model_id else model,
        usage,
        usage.identities,
        fallback,
    )


def _gen(blob: bytes, fallback: str, default_when: float) -> list[Response]:
    root = _fields(blob)
    chat = _nested(root, 1)
    if not chat:
        return []
    generation_info = _nested(chat, 9)
    when = _timestamp(_bytes(generation_info, 4))
    model = _model(_text(chat, 19) or _text(chat, 21), _int(chat, 3))
    usages = [_usage(_bytes(chat, 4))]
    usages += [_usage(_bytes(_fields(blob), 2)) for blob in _bytes_all(chat, 17)]
    return [
        response
        for i, usage in enumerate(usages)
        if (response := _response(usage, when, model, f"{fallback}:{i}", default_when)) is not None
    ]


def _step(blob: bytes, fallback: str, default_when: float) -> list[Response]:
    fields = _fields(blob)
    info = _nested(fields, 24)
    model = _model(_text(info, 12) or _text(info, 8), _int(info, 1))
    when = _timestamp(_bytes(fields, 8) or _bytes(fields, 1))
    usages = [_usage(_bytes(fields, 9))]
    usages += [_usage(_bytes(_fields(blob), 2)) for blob in _bytes_all(fields, 28)]
    return [
        response
        for i, usage in enumerate(usages)
        if (response := _response(usage, when, model, f"{fallback}:{i}", default_when)) is not None
    ]


def _merge(a: Response, b: Response) -> Response:
    ua, ub = a.usage, b.usage
    merged = Usage(
        max(ua.input, ub.input),
        max(ua.output, ub.output),
        max(ua.cache_read, ub.cache_read),
        max(ua.cache_write, ub.cache_write),
        max(ua.thinking, ub.thinking),
        ua.model_id or ub.model_id,
        tuple(dict.fromkeys(a.identities + b.identities)),
    )
    model = b.model if a.model == "gemini-internal-model" else a.model
    return Response(min(a.when, b.when), model, merged, merged.identities, a.fallback_id)


def _roots() -> list[Path]:
    override = os.environ.get("ANTIGRAVITY_DATA_DIR")
    if override is not None:
        return [Path(item.strip()) for item in override.split(",") if item.strip()]
    return [Path.home() / part for part in DEFAULT_ROOTS]


class AntigravityWatcher:
    """Poll changed DB/WAL pairs; leave all cost and history to ccusage."""

    BACKFILL = 2 * 3600
    RECENT = 300
    ROW_TAIL = 64
    RECHECK = 4
    MAX_IDENTITIES = 40_000

    def __init__(self, roots: list[Path] | None = None) -> None:
        self.roots = _roots() if roots is None else roots
        self.files: dict[str, tuple[tuple[int, ...], dict[str, int]]] = {}
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.last_error = ""

    def _paths(self) -> list[Path]:
        paths: set[Path] = set()
        for root in self.roots:
            folder = root / "conversations" if (root / "conversations").is_dir() else root
            if folder.is_dir():
                paths.update(folder.glob("*.db"))
        return sorted(paths)

    @staticmethod
    def _signature(path: Path) -> tuple[int, ...] | None:
        try:
            db = path.stat()
            try:
                wal = path.with_name(path.name + "-wal").stat()
                return (db.st_mtime_ns, db.st_size, wal.st_mtime_ns, wal.st_size)
            except OSError:
                return (db.st_mtime_ns, db.st_size, 0, 0)
        except OSError:
            return None

    def _read(
        self, path: Path, previous: dict[str, int], fallback_time: float
    ) -> tuple[list[Response], dict[str, int]]:
        responses: list[Response] = []
        maxima = dict(previous)
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as db:
            for table, column, parse in (
                ("steps", "metadata", _step),
                ("gen_metadata", "data", _gen),
            ):
                if table in previous:
                    rows = db.execute(
                        f"SELECT idx, {column} FROM {table} "
                        f"WHERE idx >= ? AND {column} IS NOT NULL ORDER BY idx",
                        (previous[table] - self.RECHECK + 1,),
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"SELECT idx, {column} FROM {table} "
                        f"WHERE {column} IS NOT NULL ORDER BY idx DESC LIMIT ?",
                        (self.ROW_TAIL,),
                    ).fetchall()
                    rows.reverse()
                for idx, blob in rows:
                    maxima[table] = max(idx, maxima.get(table, idx))
                    responses.extend(parse(blob, f"{path}:{table}:{idx}", fallback_time))
        return responses, maxima

    def _unique(self, responses: list[Response]) -> list[Response]:
        merged: list[Response] = []
        index: dict[str, int] = {}
        for response in responses:
            keys = response.identities or (response.fallback_id,)
            slot = next((index[key] for key in keys if key in index), None)
            if slot is None:
                slot = len(merged)
                merged.append(response)
            else:
                merged[slot] = _merge(merged[slot], response)
            for key in merged[slot].identities or (merged[slot].fallback_id,):
                index[key] = slot
        fresh = []
        for response in merged:
            keys = response.identities or (response.fallback_id,)
            if any(key in self.seen for key in keys):
                continue
            for key in keys:
                if len(self.seen) >= self.MAX_IDENTITIES:
                    self.seen.popitem(last=False)
                self.seen[key] = None
            fresh.append(response)
        return fresh

    def poll(self, now: float | None = None, initial: bool = False) -> list[Response]:
        now = time.time() if now is None else now
        self.last_error = ""
        collected: list[Response] = []
        for path in self._paths():
            signature = self._signature(path)
            if signature is None:
                continue
            key = str(path)
            previous = self.files.get(key)
            if previous is not None and previous[0] == signature:
                continue
            touched = max(signature[0], signature[2]) / 1e9
            if previous is None and initial and now - touched > self.BACKFILL:
                self.files[key] = (signature, {})
                continue
            cutoff = now - (self.BACKFILL if previous is None else self.RECENT)
            try:
                rows, maxima = self._read(path, previous[1] if previous else {}, touched)
            except (OSError, sqlite3.Error, ValueError) as exc:
                self.last_error = f"Antigravity {type(exc).__name__}"
                continue  # retry next sweep without advancing this file
            self.files[key] = (signature, maxima)
            collected.extend(row for row in rows if cutoff <= row.when <= now + 2)
        return sorted(self._unique(collected), key=lambda row: row.when)
