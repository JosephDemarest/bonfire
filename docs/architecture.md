# Architecture

## Modules

| module | job |
|---|---|
| `collector` | the background process: polling loops, leases, authenticated loopback API |
| `client` | discovers or starts the collector and holds one lease |
| `ccusage` | finds and runs the pinned ccusage, and owns every child process |
| `snapshot` | one refresh: fetch, split, merge, cache |
| `remote`, `remote_helper` | usage from other machines over SSH |
| `tailer`, `antigravity` | individual responses from JSONL logs and SQLite metadata |
| `activity` | bounded rolling windows over those responses |
| `metrics` | everything the views show, derived once per snapshot |
| `charts`, `theme`, `formatting` | drawing primitives, palette, number formats |
| `widgets`, `panels`, `views` | the overview, the ten detail views, and their registry |
| `app`, `cli` | the Textual app and the command line |
| `demo` | synthetic data through the real collector |

Everything the collector imports is standard library only, so it can run on the base interpreter without the
virtual environment.

## Collector

Clients find the collector through `runtime.json` in the state directory, which holds its port and a random
bearer token. The server binds to `127.0.0.1` only, and the client bypasses any configured HTTP proxy.

| endpoint | |
|---|---|
| `GET /v1/activity` | live counters, recent events and health, without the large aggregates |
| `GET /v1/snapshot` | the same plus ccusage's sections and blocks |
| `GET /v1/health` | per-source status |
| `POST /v1/heartbeat`, `/v1/release` | renew or end a lease |
| `POST /v1/refresh` | ask for new aggregates; requests coalesce |

Clients poll `/v1/activity` and fetch the full snapshot only when its timestamps change.

- **Startup races.** Two terminals opened together both try to start a collector. An OS file lock lets one
  win, and the loser exits. The OS releases the lock after a crash, so there is no stale PID file to clean up.
- **Leases.** A lease lasts 45 seconds and clients renew every 15. With none left, the collector exits after 60.
- **Sleep.** On resume every lease looks expired at once. A gap of more than ten seconds between steps is read
  as a suspend, and leases get a fresh window.
- **Partial failure.** Sections and blocks come from separate ccusage runs. If one fails, its last good value
  and timestamp stay. Retries back off from 30 seconds to the normal three-minute interval.
- **Timeouts.** `bun x` and `npx` are launchers. A timeout kills the whole process tree, because an orphaned
  child would keep the output pipe open and stall the refresh.

## Live activity

The tailer polls modification times every two seconds and reads only the bytes appended since. A half-written
line waits for the next sweep. Only files touched in the last six hours are followed.

`ActivityStore` keeps exact timestamps inside one-second buckets, so "output in the last 60 seconds" is a true
sliding window over `(now - 60, now]`, not a sum of coarse bins. Memory is capped by timestamps, identities and
harnesses, and hitting a cap marks the history as incomplete.

## Aggregates

ccusage has one adapter for the whole pi-agent family, so pi, omp and any omp profile arrive as one `pi` row.
Bonfire runs one extra pass per session tree with `PI_AGENT_DIR` pointed at that tree alone, then swaps the
rows in under their own names:

| tree | reported as |
|---|---|
| `~/.pi/agent` | `pi` |
| `~/.omp/agent` | `omp` |
| `~/.omp/profiles/codex/agent` | `ompx` |
| `~/.omp/profiles/<name>/agent` | `omp:<name>` |

This is a relabelling: every number stays ccusage's own. It is also all or nothing. If a pass fails, or the
parts miss the combined row by more than 0.5%, the combined row stays and the title bar says so. A partial
split would drop tokens or count them twice.

## Pricing

[`pricing-overrides.json`](../src/bonfire/pricing-overrides.json) goes to ccusage with `--config` and does two
things.

It sets `"mode": "calculate"`. By default ccusage believes a harness that logs its own cost, and a harness can
log the wrong rate. In calculate mode, every model with a known rate is priced from its tokens. A model
without one keeps the harness's figure, and the totals view names it.

It adds rates that ccusage 20.0.26 lacks, in USD per million tokens:

| model | input | output | cache write | cache read | checked |
|---|---:|---:|---:|---:|---|
| Claude Sonnet 5.5 | 2 | 10 | 2.50 | 0.10 | October 19, 2026 |
| Claude Haiku 5.5 (prompt up to 100K) | 0.10 | 0.50 | 0.125 | 0.01 | October 19, 2026 |
| GPT-6.1 Sol | 2 | 10 | 2.50 | 0.10 | October 1, 2026 |
| `kilo-auto/free`, `openrouter/free` | 0 | 0 | 0 | 0 | September 23, 2026 |

Sources: [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing),
[OpenAI](https://developers.openai.com/api/docs/pricing),
[Kilo](https://kilo.ai/docs/getting-started/rate-limits-and-costs),
[OpenRouter](https://openrouter.ai/openrouter/free/). Check them before relying on a figure: prices change and
this table does not update itself.

An override holds one flat rate per token type, which leaves two known undercounts. Haiku 5.5 requests with
prompts over 100K tokens bill at five times the listed rate, and GPT-6.1 Sol has a tier above 272K. Drop each
override once ccusage ships its own rate. Raising `SNAPSHOT_VERSION` with any price change discards totals
cached under the old one.

## Other machines

Each host in `BONFIRE_REMOTES` is reached twice per refresh over SSH. `remote_helper.py` is sent inline, so
nothing is installed there except the pinned ccusage under `~/.local/share/bonfire`. The host needs `python3`,
and `npm` the first time.

- **Claude logs are mirrored here**, not summed there. Only appended bytes cross the wire after the first copy.
  ccusage then de-duplicates by message, which matters because a desktop client can keep a local copy of
  sessions it ran remotely, and adding the host's totals would count those twice. Paths from the far side are
  validated before anything is written.
- **Everything else is summed there** with the same ccusage version and prices, then merged by day, agent and
  model. A host on a different UTC offset is refused, since days would not line up.
- **An unreachable host is not an error.** Its last good numbers stay in, with their age in the title bar.

Point `BONFIRE_REMOTES` only at machines you control. The helper runs with your account there.
