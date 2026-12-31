# Bonfire

**Mission control for coding agents.** One terminal showing what Claude Code, Codex and every other
agent on your machine are producing right now, and what the last few months would have cost at API prices.

![Bonfire's overview: headline tiles, a five-minute output chart, harness roster, response feed and history](docs/assets/overview.png)

> **What the numbers are.** Live output/min is recorded response tokens, not streaming tok/s. Costs are
> API-equivalent estimates, not subscription bills. The screenshots here are synthetic: `bonfire --demo`.

## Try it

Needs [uv](https://docs.astral.sh/uv/). The demo reads no logs and starts no other program:

```bash
uvx --from git+https://github.com/JosephDemarest/bonfire bonfire --demo
```

On your own usage:

```bash
uv tool install git+https://github.com/JosephDemarest/bonfire
bonfire
```

That also needs [Bun](https://bun.sh) or Node, because the accounting is done by
[ccusage](https://github.com/ccusage/ccusage). Bonfire fetches one pinned version from npm on the first
refresh. Icons in the detail views want a [Nerd Font](https://www.nerdfonts.com); `--ascii` does without.

## Eleven views

| | |
|---|---|
| ![Harness race and treemap](docs/assets/race.png) **Harnesses.** Spend per agent, then a treemap of where it went by model. | ![Model migration](docs/assets/river.png) **Models.** Which model displaced which, day by day. |
| ![Token totals](docs/assets/totals.png) **Totals.** The full ledger, per harness and per model. | ![Work rhythm](docs/assets/rhythm.png) **Rhythm.** When the work actually happens. |

Also: live burn for the current five-hour block, a response ticker, a spend calendar, cache leverage,
cost per million output tokens, and thinking share. All eleven are in the [gallery](docs/gallery.md).

| key | action |
|---|---|
| `1`…`9`, `0`, `-` | jump to a view |
| `tab` / `shift+tab`, `→` / `←`, `l` / `h` | next / previous view |
| `r` | refresh now |
| `a` | ASCII chart marks, no Nerd Font |
| `m` | motion: lively, spectacle, off |
| `q` | quit |

| option | effect |
|---|---|
| `--demo` | synthetic data, labelled as such |
| `--snapshot` | print the headline numbers and exit |
| `--diagnostics` | print collector health as JSON |
| `--view NAME`, `--harness codex\|claude` | open on one view, or one agent's activity |
| `--motion MODE`, `--ascii` | override the saved look |

## How it works

```mermaid
flowchart LR
    logs[("Session logs<br/>JSONL and SQLite")] -->|"tail, every 2 s"| C
    logs --> CC["ccusage (pinned)"] -->|"JSON, every 3 min"| C
    far["Other machines"] -.->|"ssh, optional"| C
    C["Collector<br/>one per user, loopback + token"] --> T1["Terminal"]
    C --> T2["Another terminal"]
    C --> D["Stream Deck plugin"]
```

**It is a layer over ccusage, not a fork.** ccusage parses the logs and prices the tokens, and Bonfire
drives it over `--json`. ccusage aggregates, though, and a live feed needs individual turns the moment
they hit disk, so Bonfire tails those itself.

**One collector, any number of clients.** The first client starts a small standard-library process guarded
by an OS lock. Clients hold leases, and the collector exits a minute after the last one leaves. No service,
no login item.

**A failed source never blanks a good one.** Totals, blocks and the live feed fail and recover separately.
The last good reading stays up with its real age beside it.

**It says when it doesn't know.** Unwatched time is hatched, not drawn as zero. A harness that reports no
cache writes shows `n/a`, not `0.0x`. Models without a price are listed by name instead of counted as free.

[Architecture](docs/architecture.md) covers the collector, pricing and remote hosts.
[Field notes](docs/field-notes.md) lists the log-format and terminal traps found along the way, such as
Claude Code writing each turn's usage once per content block, which doubles a naive count.

## Configuration

Everything is optional. Paths that don't exist are skipped.

| variable | meaning |
|---|---|
| `BONFIRE_REMOTES` | comma-separated SSH hosts whose usage counts too |
| `BONFIRE_ARCHIVE` | directory of older logs to include, holding `claude/` and `codex/` |
| `BONFIRE_CCUSAGE` | a specific ccusage binary |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_AGENT_DIR` | passed through to ccusage as set |

State lives in `%LOCALAPPDATA%\bonfire` on Windows and `~/.cache/bonfire` elsewhere: cached totals, the
motion preference and a rotating log. Activity records keep counts, model names and timestamps, never
message text.

## Known gaps

- Five-hour blocks, and so the burn and rhythm views, are Claude-only upstream.
- Thinking share is Codex-only: ccusage reports reasoning tokens for no other harness.
- The live feed follows this machine only. Remote hosts count toward totals.
- Two bundled price overrides cannot express a long-context tier, so very large prompts read low. See
  [pricing](docs/architecture.md#pricing).
- Day-to-day use has been on Windows. The test suite also runs on Linux and macOS in CI.
- The [Stream Deck plugin](streamdeck/README.md) is Windows-only.

## Development

```bash
uv sync
uv run pytest             # hermetic: empty home directory, no ccusage, no network
uv run pytest -m live     # reconcile against ccusage on your own logs
uv run ruff check && uv run ruff format --check && uv run pyright
```

The suite composes all eleven views at four widths, two heights, two glyph modes and three motion modes, and
checks what the terminal would really show. `scripts/screenshots.py` regenerates the images above.

## License

[MIT](LICENSE). Token accounting by [ccusage](https://github.com/ccusage/ccusage), interface built on
[Textual](https://github.com/Textualize/textual).
