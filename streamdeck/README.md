# Bonfire for Stream Deck

A Windows plugin for the Corsair Galleon 100 SD, whose built-in Stream Deck has twelve keys and two dials. It
shows **recorded Codex and Claude activity only**. A recorded response says nothing about whether an agent is
still thinking or has finished.

The keys show combined output and responses, recent presence, a three-key row per harness, and terminal, refresh
and health controls. The dials choose a harness and a metric; press either to reset it.

## Build and install

You need Node 22 or newer and Stream Deck 7.5.1 or newer. Set up Bonfire first with `uv sync` in the repository
root. Then, from this directory:

```bash
npm ci
npm run pack
```

`pack` type-checks, tests, validates with Elgato's CLI and writes a `.streamDeckPlugin` file to `dist/`. Open it
in Stream Deck and accept the separate **Bonfire · Codex + Claude** profile. Existing profiles are untouched.

The plugin attaches to whichever Bonfire collector is running. To let it start one by itself, point it at this
checkout and restart Stream Deck:

```powershell
setx BONFIRE_PROJECT_DIR "C:\path\to\bonfire"
```

With that set, it refuses to attach to another checkout's collector. It starts one through
`.venv\Scripts\pythonw.exe`, which never opens a console window, and only when none is running.

## Behaviour

The plugin polls the compact activity endpoint every two seconds and renews its lease every fifteen, even when
its profile is hidden. The collector's token stays in the plugin process and never enters a profile or key
setting. Values from a source that stopped updating are marked stale.

Each key's inspector sets its card, harness, metric, label, colour and display mode, and shows connection
diagnostics.

If a development link made with `streamdeck link` doesn't appear, quit Stream Deck from its tray menu and
reopen it: the CLI's restart request is ignored unless developer mode is on.

## Tests

`npm run check` builds, type-checks and runs the Node tests. One test boots the built plugin on the Node runtime
bundled with Stream Deck and is skipped when that isn't installed. Behaviour on the physical device still needs
a look at the device.
