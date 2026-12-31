"""The live tailer against synthetic session files."""

import json
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bonfire.tailer import Tailer

TS = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")


def claude_line(msg_id: str, out: int, ts: str = TS) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": ts,
            "uuid": msg_id + "-u",
            "requestId": "req_" + msg_id,
            "message": {
                "id": msg_id,
                "model": "claude-opus-5",
                "role": "assistant",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": out,
                    "cache_read_input_tokens": 41105,
                    "cache_creation_input_tokens": 21953,
                    "output_tokens_details": {"thinking_tokens": 477},
                },
            },
        }
    )


def codex_lines(usages: list[int], model: str = "gpt-5.6-sol") -> list[str]:
    out = [json.dumps({"type": "turn_context", "timestamp": TS, "payload": {"model": model}})]
    for u in usages:
        out.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": TS,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 900,
                                "cache_write_input_tokens": 0,
                                "output_tokens": u,
                                "reasoning_output_tokens": 5,
                                "total_tokens": 1000 + u,
                            }
                        },
                        "rate_limits": {"primary": {"used_percent": 42.5}},
                    },
                }
            )
        )
    return out


def omp_line(entry_id: str, out: int) -> str:
    return json.dumps(
        {
            "type": "message",
            "id": entry_id,
            "timestamp": TS,
            "message": {
                "role": "assistant",
                "model": "deepseek-v4-flash",
                "provider": "opencode-go",
                "usage": {
                    "input": 10,
                    "output": out,
                    "cacheRead": 500,
                    "cacheWrite": 20,
                    "reasoningTokens": 7,
                },
            },
        }
    )


class Fixture:
    """A Tailer pointed at a temp tree instead of the real home directory."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        for sub in ("claude", "codex", "omp"):
            (tmp / sub).mkdir(parents=True, exist_ok=True)
        self.tailer = Tailer(antigravity_roots=[])
        self.tailer.sources = [
            ("claude", str(tmp / "claude/*.jsonl")),
            ("codex", str(tmp / "codex/*.jsonl")),
            ("omp", str(tmp / "omp/*.jsonl")),
        ]

    def write(self, harness: str, name: str, lines: list[str], append: bool = False) -> Path:
        p = self.tmp / harness / f"{name}.jsonl"
        with open(p, "a" if append else "w", encoding="utf-8") as fh:
            for ln in lines:
                fh.write(ln + "\n")
        return p

    def write_partial(self, harness: str, name: str, text: str) -> Path:
        p = self.tmp / harness / f"{name}.jsonl"
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(text)
        return p


@pytest.fixture
def fx(tmp_path) -> Fixture:
    return Fixture(tmp_path)


def test_parsing_each_harness_format(fx) -> None:
    fx.write("claude", "a", [claude_line("msg1", 805)])
    fx.write("codex", "b", codex_lines([50]))
    fx.write("omp", "c", [omp_line("e1", 33)])
    events = fx.tailer.poll()  # first sweep backfills recent files
    by = {e.harness: e for e in events}

    assert len(by) == 3, "all three harnesses produced an event"
    c = by.get("claude")
    assert c and (c.output, c.cache_read, c.cache_write, c.thinking) == (805, 41105, 21953, 477), (
        "claude tokens map correctly"
    )
    assert c and c.model == "claude-opus-5", "claude model is read"

    x = by.get("codex")
    assert x and (x.output, x.cache_read, x.thinking) == (50, 900, 5), "codex tokens map correctly"
    assert x is not None and x.input == 100 and x.total == 1050, (
        "codex cached input is included once"
    )
    assert x and x.model == "gpt-5.6-sol", "codex model comes from turn_context"
    assert fx.tailer.quota.get("codex") == 42.5, "codex rate limit is captured"

    o = by.get("omp")
    assert o and (o.output, o.cache_read, o.cache_write) == (33, 500, 20), (
        "omp tokens map correctly"
    )
    # omp reports reasoning tokens under its own key; reading only Claude's and
    # Codex's left the ticker's think column permanently zero for omp and ompx.
    assert o and o.thinking == 7, "omp reasoning tokens reach the ticker"
    assert c and c.total == c.input + c.output + c.cache_read + c.cache_write, (
        "total is the sum of the parts"
    )


def session_meta(model: str | None) -> str:
    """A codex session_meta line. Real ones are ~22 KB of base instructions."""
    prov = {"provenance": {"model": model}} if model else {}
    return json.dumps(
        {
            "type": "session_meta",
            "timestamp": TS,
            "payload": {
                "session_id": "s",
                "model_provider": "openai",
                "base_instructions": {"text": "x" * 2000, **prov},
            },
        }
    )


def filler(n_bytes: int) -> list[str]:
    """Lines the tailer parses and ignores, to push events out of a window."""
    line = json.dumps({"type": "response_item", "payload": {"pad": "x" * 900}})
    return [line] * (n_bytes // (len(line) + 1) + 1)


def test_codex_model_seed() -> None:
    """A codex model has to survive a session that started before bonfire did.

    Only `turn_context` and `session_meta` name the model, both live near the
    top of the file, and `token_count` carries none - so tailing the last
    512 KB of a 34 MB session learns nothing and every row reads "?".
    """

    # An ordinary session: session_meta carries the model at byte 0, and the
    # first turn_context is far past the head - 200 KB in, on real files.
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        fx.write(
            "codex",
            "long",
            [
                session_meta("gpt-6-astra"),
                *filler(100 * 1024),
                json.dumps(
                    {"type": "turn_context", "timestamp": TS, "payload": {"model": "gpt-6-astra"}}
                ),
                *filler(600 * 1024),
                *codex_lines([64])[1:],
            ],
        )
        size = (Path(td) / "codex" / "long.jsonl").stat().st_size
        assert size > Tailer.TAIL_BYTES, "the fixture is longer than the tail window"
        ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
        assert ev and ev[0].model == "gpt-6-astra", "a long session still reports its model"

    # A codex-auto-review session: no model in session_meta at all, but its
    # first turn_context lands inside the head.
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        fx.write(
            "codex",
            "review",
            [
                session_meta(None),
                *filler(20 * 1024),
                json.dumps(
                    {
                        "type": "turn_context",
                        "timestamp": TS,
                        "payload": {"model": "codex-auto-review"},
                    }
                ),
                *filler(600 * 1024),
                *codex_lines([21])[1:],
            ],
        )
        ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
        assert ev and ev[0].model == "codex-auto-review", (
            "a session with no model in session_meta uses turn_context"
        )

    # Both present: turn_context is per-turn, so it is the one that knows a
    # sub-agent is running a different model.
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        fx.write(
            "codex",
            "both",
            [
                session_meta("gpt-6-astra"),
                json.dumps(
                    {
                        "type": "turn_context",
                        "timestamp": TS,
                        "payload": {"model": "codex-auto-review"},
                    }
                ),
                *filler(600 * 1024),
                *codex_lines([9])[1:],
            ],
        )
        ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
        assert ev and ev[0].model == "codex-auto-review", "turn_context outranks session_meta"

    # The head is read once per file, not once per sweep.
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        p = fx.write(
            "codex",
            "once",
            [session_meta("gpt-6-astra"), *filler(600 * 1024), *codex_lines([5])[1:]],
        )
        fx.tailer.poll()
        assert str(p) in fx.tailer.seeded, "the head read is recorded so it happens once"
        fx.write("codex", "once", codex_lines([6])[1:], append=True)
        ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
        assert ev and all(e.model == "gpt-6-astra" for e in ev), "later turns keep the seeded model"

    # Nothing to learn must not crash or invent a model.
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        fx.write("codex", "bare", codex_lines([3])[1:])
        ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
        assert ev and ev[0].model == "?", "a file naming no model reports '?' rather than guessing"


def test_duplicate_suppression(fx) -> None:
    # Claude writes one entry per content block, all sharing message.id.
    fx.write("claude", "d", [claude_line("dup1", 805)] * 4 + [claude_line("dup2", 12)])
    events = [e for e in fx.tailer.poll() if e.harness == "claude"]
    assert len(events) == 2, "four entries for one turn collapse to one"
    assert sorted(e.output for e in events) == [12, 805], "the distinct turn still comes through"

    fx.write("codex", "e", codex_lines([7, 7, 7, 9]))
    ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
    assert len(ev) == 2, "consecutive identical codex counts collapse"

    # Equal per-turn counts can belong to two real consecutive turns. A changed
    # cumulative total distinguishes them from a repeated streaming record.
    cumulative_lines = codex_lines([12, 12, 12])
    for index, multiplier in enumerate((1, 2, 2), start=1):
        record = json.loads(cumulative_lines[index])
        record["payload"]["info"]["total_token_usage"] = {
            "input_tokens": 1000 * multiplier,
            "cached_input_tokens": 900 * multiplier,
            "output_tokens": 12 * multiplier,
            "reasoning_output_tokens": 5 * multiplier,
            "total_tokens": 1012 * multiplier,
        }
        cumulative_lines[index] = json.dumps(record)
    fx.write("codex", "distinct-cumulative", cumulative_lines)
    ev = [e for e in fx.tailer.poll() if e.harness == "codex"]
    assert len(ev) == 2 and [e.output for e in ev] == [12, 12], (
        "equal Codex per-turn counts with changed cumulative totals stay distinct"
    )
    assert len({e.event_id for e in ev}) == 2, "the repeated cumulative Codex record is suppressed"

    fx.write("omp", "f", [omp_line("same", 5), omp_line("same", 5), omp_line("other", 6)])
    ev = [e for e in fx.tailer.poll() if e.harness == "omp"]
    assert len(ev) == 2, "repeated omp entry ids are dropped"

    assert (
        fx.tailer.seen_order.maxlen == 40000
        and len(fx.tailer.seen_ids) <= fx.tailer.seen_order.maxlen
    ), "the seen-id set is bounded"


def test_offsets_partial_lines_and_truncation(fx) -> None:
    p = fx.write("claude", "g", [claude_line("g1", 1)])
    fx.tailer.poll()
    before = fx.tailer.offsets[str(p)]
    assert before == p.stat().st_size, "offset lands at end of file"

    assert fx.tailer.poll() == [], "a quiet sweep yields nothing"

    # A half-written line must not be consumed or parsed.
    fx.write_partial("claude", "g", '{"type":"assistant","timestam')
    assert fx.tailer.poll() == [], "a partial line is ignored"
    assert fx.tailer.offsets[str(p)] == before, "offset does not advance past a partial line"

    # Completing the line makes it readable.
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write(claude_line("g2", 77) + "\n")
    ev = [e for e in fx.tailer.poll() if e.harness == "claude"]
    assert [e.output for e in ev] == [77], "the completed line is picked up next sweep"

    # Truncation must reset rather than seek past the end.
    p.write_text(claude_line("g3", 5) + "\n", encoding="utf-8")
    ev = [e for e in fx.tailer.poll() if e.harness == "claude"]
    assert [e.output for e in ev] == [5], "a truncated file restarts from the top"


def test_backfill() -> None:
    with tempfile.TemporaryDirectory() as td:
        fx = Fixture(Path(td))
        p = fx.write("claude", "old", [claude_line("o1", 3)])
        old = time.time() - 5 * 3600  # older than BACKFILL, inside WINDOW
        import os

        os.utime(p, (old, old))
        fx.write("claude", "new", [claude_line("n1", 4)])

        events = fx.tailer.poll()
        outs = sorted(e.output for e in events)
        assert outs == [4], "first sweep backfills only recently-touched files"
        assert str(p) in fx.tailer.offsets, "the stale file still gets an offset recorded"

        # Appending to the previously-stale file is picked up normally.
        fx.write("claude", "old", [claude_line("o2", 9)], append=True)
        outs = sorted(e.output for e in fx.tailer.poll())
        assert outs == [9], "a dormant file resumes without replaying history"
