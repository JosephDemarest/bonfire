"""Follow session logs on disk and turn new lines into response events.

ccusage aggregates; a live feed needs individual turns the moment they land.
"""

from __future__ import annotations

import glob
import json
import math
import os
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from bonfire.antigravity import AntigravityWatcher
from bonfire.ccusage import pi_roots
from bonfire.formatting import parse_time


@dataclass
class TickEvent:
    when: datetime
    harness: str
    model: str
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    thinking: int = 0
    seen_at: float = 0.0
    event_id: str | None = None

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


class Tailer:
    """Follows JSONL sessions and Antigravity response metadata.

    Windows has no inotify, so this polls mtime; a sweep of a thousand files
    takes tens of milliseconds. Only files touched recently are read. The rest
    just have their offset recorded, so a long-dormant file cannot replay its
    whole history when it wakes.
    """

    WINDOW = 6 * 3600  # only follow files touched this recently
    BACKFILL = 2 * 3600  # on first sweep, show turns from this far back
    TAIL_BYTES = 512 * 1024
    # Enough to reach a codex session's `session_meta` (byte 0, ~22 KB) and,
    # in a short session, its first `turn_context` (~39 KB). See _seed_model.
    HEAD_BYTES = 64 * 1024

    def __init__(self, antigravity_roots: list[Path] | None = None) -> None:
        home = Path.home()
        # The pi family comes from pi_roots so the ticker and the aggregate
        # sub-passes can never disagree about which trees exist.
        self.sources: list[tuple[str, str]] = [
            ("claude", str(home / ".claude/projects/*/*.jsonl")),
            ("codex", str(home / ".codex/sessions/*/*/*/rollout-*.jsonl")),
        ] + [(label, str(root / "sessions/*/*.jsonl")) for label, root in pi_roots()]
        self.antigravity = AntigravityWatcher(antigravity_roots)
        self.live_warning = ""
        self.offsets: dict[str, int] = {}
        self.model_hint: dict[str, str] = {}  # codex: last turn_context model
        self.seeded: set[str] = set()  # codex files whose head we read
        self.quota: dict[str, float] = {}
        self.primed = False
        # Claude Code writes one `assistant` entry per content block, each
        # repeating the whole turn's usage - 464 entries for 235 real turns in
        # a sampled file. Without this, a tail double-counts roughly 2x.
        self.seen_ids: set[str] = set()
        self.seen_order: deque[str] = deque(maxlen=40000)
        # Codex re-emits token_count while streaming. Cumulative usage separates
        # equal-sized responses; without it, retain consecutive-repeat suppression.
        self.last_usage: dict[str, tuple] = {}

    def _fresh(self, key: str | None) -> bool:
        if not key:
            return True
        if key in self.seen_ids:
            return False
        if len(self.seen_order) == self.seen_order.maxlen:
            self.seen_ids.discard(self.seen_order[0])
        self.seen_order.append(key)
        self.seen_ids.add(key)
        return True

    # -- reading -----------------------------------------------------------

    def _read_new(self, path: str, start: int) -> tuple[str, int]:
        """Read whole lines only; a half-written line stays for the next sweep."""
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                chunk = fh.read()
        except OSError:
            return "", start
        cut = chunk.rfind(b"\n")
        if cut < 0:
            return "", start
        return chunk[: cut + 1].decode("utf-8", "replace"), start + cut + 1

    def _tail(self, path: str) -> str:
        """The last chunk of a file, starting at a line boundary."""
        try:
            size = os.path.getsize(path)
            start = max(0, size - self.TAIL_BYTES)
            with open(path, "rb") as fh:
                fh.seek(start)
                chunk = fh.read()
        except OSError:
            return ""
        if start == 0:
            # The whole file fits: the first line is complete, so keep it.
            return chunk.decode("utf-8", "replace")
        cut = chunk.find(b"\n")  # we seeked mid-file; drop the partial head
        return chunk[cut + 1 :].decode("utf-8", "replace") if cut >= 0 else ""

    def _seed_model(self, path: str) -> None:
        """Learn a codex session's model from the head of its file.

        Only two events name the model - `turn_context` and `session_meta` -
        and a `token_count` carries none at all. Codex emits `turn_context`
        just a handful of times per session (11 in a 34 MB file), so tailing a
        session that started before bonfire did essentially never reaches one,
        which left most codex rows in the ticker showing "?".

        Both live near the top, so one bounded read of the head settles it.
        They are complementary rather than redundant: an ordinary session
        carries the model in `session_meta` at byte 0 but does not reach a
        `turn_context` until ~200 KB in, while a `codex-auto-review` session
        has no model in `session_meta` at all and its first `turn_context` at
        ~39 KB. Measured across ten live sessions, the pair covers all of them
        and never disagrees.

        `turn_context` wins where both are present: it is per-turn, so it is
        the one that knows about a sub-agent running a different model. Live
        `turn_context` events still override this later.
        """
        if path in self.seeded:
            return
        self.seeded.add(path)
        if path in self.model_hint:
            return
        try:
            with open(path, "rb") as fh:
                head = fh.read(self.HEAD_BYTES)
        except OSError:
            return
        fallback = None
        for line in head.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue  # the last line of a bounded read is usually cut off
            pl = o.get("payload") or {}
            if o.get("type") == "turn_context" and pl.get("model"):
                self.model_hint[path] = pl["model"]
                return
            if o.get("type") == "session_meta":
                prov = (pl.get("base_instructions") or {}).get("provenance") or {}
                fallback = prov.get("model") or fallback
        if fallback:
            self.model_hint[path] = fallback

    # -- parsing -----------------------------------------------------------

    def _parse(self, harness: str, path: str, text: str) -> list[TickEvent]:
        out: list[TickEvent] = []
        seen = time.time()
        if harness == "codex":
            # Once per file, before any event from it can ask for the model.
            self._seed_model(path)
        for line in text.splitlines():
            try:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                kind = o.get("type")

                if harness == "claude" and kind == "assistant":
                    msg = o.get("message") or {}
                    u = msg.get("usage") or {}
                    if not u:
                        continue
                    ident = msg.get("id") or o.get("requestId")
                    if not self._fresh(f"claude:{ident}" if ident else None):
                        continue
                    when = parse_time(o.get("timestamp"))
                    out.append(
                        TickEvent(
                            when=when or datetime.now().astimezone(),
                            harness=harness,
                            model=msg.get("model", "?"),
                            input=u.get("input_tokens", 0),
                            output=u.get("output_tokens", 0),
                            cache_read=u.get("cache_read_input_tokens", 0),
                            cache_write=u.get("cache_creation_input_tokens", 0),
                            thinking=(u.get("output_tokens_details") or {}).get(
                                "thinking_tokens", 0
                            ),
                            seen_at=seen,
                            event_id=f"claude:{ident}" if ident else None,
                        )
                    )

                elif harness == "codex":
                    pl = o.get("payload") or {}
                    # token_count events carry no model, so remember the last one
                    # turn_context announced for this file.
                    if kind == "turn_context" and pl.get("model"):
                        self.model_hint[path] = pl["model"]
                    elif kind == "event_msg" and pl.get("type") == "token_count":
                        info = pl.get("info") or {}
                        u = info.get("last_token_usage") or {}
                        if not u:
                            continue
                        # Equal-sized responses are distinct when the session total advances.
                        cumulative = info.get("total_token_usage") or {}
                        fingerprint = (tuple(sorted(u.items())), tuple(sorted(cumulative.items())))
                        if self.last_usage.get(path) == fingerprint:
                            continue
                        self.last_usage[path] = fingerprint
                        rl = (pl.get("rate_limits") or {}).get("primary") or {}
                        pct = rl.get("used_percent")
                        # json.loads accepts NaN, which the API's strict encoder rejects.
                        if isinstance(pct, (int, float)) and math.isfinite(pct):
                            self.quota["codex"] = pct
                        when = parse_time(o.get("timestamp"))
                        out.append(
                            TickEvent(
                                when=when or datetime.now().astimezone(),
                                harness=harness,
                                model=self.model_hint.get(path, "?"),
                                # Codex input includes cached input; expose disjoint categories.
                                input=max(
                                    0,
                                    u.get("input_tokens", 0)
                                    - u.get("cached_input_tokens", 0)
                                    - u.get("cache_write_input_tokens", 0),
                                ),
                                output=u.get("output_tokens", 0),
                                cache_read=u.get("cached_input_tokens", 0),
                                cache_write=u.get("cache_write_input_tokens", 0),
                                thinking=u.get("reasoning_output_tokens", 0),
                                seen_at=seen,
                                event_id=f"codex:{path}:{o.get('timestamp')}:{fingerprint}",
                            )
                        )

                elif kind == "message":  # omp, ompx, pi share the pi-agent format
                    msg = o.get("message") or {}
                    if msg.get("role") != "assistant":
                        continue
                    u = msg.get("usage") or {}
                    if not u:
                        continue
                    if not self._fresh(f"{harness}:{o.get('id')}" if o.get("id") else None):
                        continue
                    when = parse_time(o.get("timestamp"))
                    out.append(
                        TickEvent(
                            when=when or datetime.now().astimezone(),
                            harness=harness,
                            model=msg.get("model", "?"),
                            input=u.get("input", 0),
                            output=u.get("output", 0),
                            cache_read=u.get("cacheRead", 0),
                            cache_write=u.get("cacheWrite", 0),
                            thinking=u.get("reasoningTokens", 0),
                            seen_at=seen,
                            event_id=f"{harness}:{o.get('id')}" if o.get("id") else None,
                        )
                    )
            except (TypeError, ValueError, AttributeError, OverflowError, KeyError):
                continue  # malformed source record must not stop the sweep
        return [
            e
            for e in out
            if all(
                isinstance(n, int) and n >= 0
                for n in (e.input, e.output, e.cache_read, e.cache_write, e.thinking)
            )
        ]

    # -- sweeping ----------------------------------------------------------

    def poll(self) -> list[TickEvent]:
        events: list[TickEvent] = []
        now = time.time()
        first = not self.primed
        self.primed = True

        for harness, pattern in self.sources:
            for path in glob.glob(pattern):
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                stale = now - st.st_mtime > self.WINDOW

                if first:
                    # Backfill only from files touched very recently, so the
                    # panel opens with context instead of an empty box.
                    self.offsets[path] = st.st_size
                    if now - st.st_mtime <= self.BACKFILL:
                        events.extend(self._parse(harness, path, self._tail(path)))
                    continue

                if stale:
                    self.offsets.setdefault(path, st.st_size)
                    continue

                start = self.offsets.get(path)
                if start is None:
                    # A file we have never seen, touched recently, is a session
                    # that just started. Read it from the top - skipping to EOF
                    # would silently swallow the opening turns.
                    start = 0
                if st.st_size < start:  # truncated or rotated
                    start = 0
                if st.st_size == start:
                    continue
                text, new_off = self._read_new(path, start)
                self.offsets[path] = new_off
                events.extend(self._parse(harness, path, text))

        for response in self.antigravity.poll(now, initial=first):
            u = response.usage
            events.append(
                TickEvent(
                    when=datetime.fromtimestamp(response.when).astimezone(),
                    harness="antigravity",
                    model=response.model,
                    input=u.input,
                    output=u.output,
                    cache_read=u.cache_read,
                    cache_write=u.cache_write,
                    thinking=u.thinking,
                    seen_at=now,
                    event_id=f"antigravity:{(response.identities or (response.fallback_id,))[0]}",
                )
            )
        self.live_warning = self.antigravity.last_error
        events.sort(key=lambda e: e.when)
        if first:
            cutoff = datetime.now().astimezone() - timedelta(seconds=self.BACKFILL)
            events = [e for e in events if e.when >= cutoff]
        return events
