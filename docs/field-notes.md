# Field notes

Things that cost time once and shouldn't again.

## Session logs

- **Claude Code writes one `assistant` entry per content block**, each repeating the whole turn's usage. In a
  sampled file that was about two entries per turn, so tailing without de-duplicating by `message.id` roughly
  doubles the count.
- **Codex re-emits identical `token_count` events while streaming**, but two real turns can also be the same
  size. The cumulative total tells them apart.
- **A Codex `token_count` doesn't say which model produced it.** Only `turn_context` and `session_meta` do, and
  both sit near the top of the file, so tailing a session that is already running never sees one. Reading the
  first 64 KB once per file covers both. `turn_context` wins, because it is per turn and knows about sub-agents
  on another model.
- **Codex input includes cached input.** The three input-side categories have to be made disjoint before adding.
- **A newly seen file is a new session**, so it is read from the top. Skipping to the end is right only for
  files that existed at startup.
- **The tail of a small file must keep its first line.** Dropping a leading fragment is correct only after a
  seek past the start.
- **`input` is not "how much context was sent".** It is the tokens neither read from cache nor written to it. At
  a high hit rate it looks implausibly small, so the totals view explains it under the table.

## ccusage

- **The whole pi family is one agent.** Nothing in the output says so; the row is simply labelled `pi`.
- **Every sub-pass also reports hermes**, which ccusage finds regardless of `PI_AGENT_DIR`. Only the `pi` rows
  may be taken, or hermes is counted once per pass.
- **A combined row makes cache reuse meaningless.** One harness reports cache writes and its sibling doesn't, so
  dividing their shared reads by one side's writes gives a wildly inflated figure.
- **Declared totals can differ from the sum of their parts.** Both values are kept and the difference is shown.

## Terminals

- **Model names contain square brackets.** Rich parses `[pi] gpt-5.6-sol` as a style tag and the prefix silently
  vanishes. Every dynamic string that reaches markup is escaped.
- **Harness names are open-ended.** One name longer than a hard-coded column shoves the rest of its row
  sideways, so columns are sized from the data.
- **Treemaps need gutters, and gutters need rounded edges.** Rounding each rectangle's position and size
  separately lets neighbours touch. Rounding their shared edge doesn't.
- **A linear heatmap shows one bright day and nothing else.** Shading by quantile keeps the ordinary days
  distinguishable.
- **A widget that reflows must measure itself.** `App.size` is stale while a resize is being handled.
- **`Console(no_color=True)` still emits bold.** Anything asserting "this fits in N columns" has to measure
  plain text.
- **Background-only drawings look blank to a no-colour console**, so tests assert on colour spans instead.
- **`hash()` is salted per process.** A fallback colour picked with it changes on every launch. `zlib.crc32`
  doesn't.

## Windows

- **A venv's `python.exe` is a launcher.** Killing its PID can leave the real interpreter running, holding locks
  and pipes. The same goes for `bunx` and `npx`.
- **A file another process has open can't be replaced.** Publishing `runtime.json` retries briefly, because
  clients poll it during startup.
- **`CREATE_NO_WINDOW` is ignored on a detached process.** Only `pythonw.exe` reliably avoids a console flash.

## Tests

- **Anchor fixtures to now.** The first sweep drops old events, so a literal timestamp passes in the morning and
  fails that afternoon.
- **Kill timeouts on purpose under load.** A timeout test that kills a launcher found a hang only when the
  machine was busy enough for the launcher to die mid-start.
