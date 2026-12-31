"""The Textual application: layout, collector delivery, motion and navigation."""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any, Protocol

from rich.markup import escape as esc
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.reactive import reactive
from textual.theme import Theme
from textual.widgets import ContentSwitcher, Footer, Static

from bonfire.activity import ActivityStore, SharedActivity
from bonfire.client import CollectorClient
from bonfire.formatting import ago
from bonfire.metrics import Metrics, build_metrics
from bonfire.panels import PANELS, Panel, Ticker
from bonfire.preferences import MOTION_MODES, load_motion, save_motion
from bonfire.snapshot import Snapshot, host_notes, load_cached
from bonfire.tailer import TickEvent
from bonfire.theme import MOCHA, blend
from bonfire.views import VIEWS
from bonfire.widgets import (
    ActivityChart,
    Instrument,
    Overview,
    ResponseFeed,
    SparkRail,
    TabStrip,
)

MOCHA_THEME = Theme(
    name="mocha",
    primary=MOCHA["mauve"],
    secondary=MOCHA["blue"],
    accent=MOCHA["sky"],
    foreground=MOCHA["text"],
    background=MOCHA["base"],
    surface=MOCHA["mantle"],
    panel=MOCHA["surface0"],
    success=MOCHA["green"],
    warning=MOCHA["yellow"],
    error=MOCHA["red"],
    dark=True,
)


class UsageClient(Protocol):
    """What the app needs from a data source; CollectorClient and the demo fit."""

    def snapshot(self) -> dict[str, Any]: ...
    def refresh(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


class Bonfire(App):
    CSS = """
    Screen { background: $background; }
    #topbar { height: 2; padding: 0 2; background: $surface; color: $foreground; }
    #tabs { height: 1; padding: 0 1; background: $panel; }
    #body { height: 1fr; }
    Overview { padding: 0 1; }
    #tiles { grid-size: 6; grid-gutter: 0 1; grid-rows: 5; height: 5; }
    StatTile { height: 5; padding: 0 1; border-bottom: solid $panel; }
    #cockpit { grid-size: 2; grid-columns: 2fr 1fr; grid-rows: 3fr 2fr;
               grid-gutter: 0 1; height: 1fr; min-height: 28; }
    Instrument { height: 1fr; padding: 0 1; border: round $panel;
                 border-title-color: $accent; overflow-y: auto; }
    ActivityChart { overflow: hidden; }
    Screen.-medium #tiles { grid-size: 3; height: 10; }
    Screen.-medium #cockpit { grid-columns: 1fr 1fr; grid-rows: 16 16 10; height: 42; }
    Screen.-medium ActivityChart { column-span: 2; }
    Screen.-medium HistorySummary { column-span: 2; }
    Screen.-narrow #tiles { grid-size: 2; height: 15; }
    Screen.-narrow #cockpit { grid-size: 1; grid-columns: 1fr; grid-rows: 16 18 14 10; height: 58; }
    Screen.-narrow #topbar { padding: 0 1; height: 3; }
    SparkRail { height: 1; padding: 0 1; background: $surface; }
    Screen.-narrow SparkRail { display: none; }
    Panel { height: 1fr; margin: 0 1; padding: 1 2; border: round $panel;
            border-title-color: $accent; overflow: auto; }
    Screen.-narrow Panel { padding: 0 1; }
    Footer { background: $surface; }
    """

    BINDINGS = [
        Binding("tab,right,l", "next_view", "next view", priority=True),
        Binding("shift+tab,left,h", "prev_view", "prev", priority=True),
        ("r", "refresh", "refresh"),
        ("a", "toggle_ascii", "ascii"),
        ("m", "toggle_motion", "motion"),
        ("q", "quit", "quit"),
        *[(view.jump, f"jump({i})", "") for i, view in enumerate(VIEWS)],
    ]

    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (80, "-medium"), (130, "-wide")]

    snapshot: reactive[Snapshot] = reactive(Snapshot, always_update=True)
    ascii_mode: reactive[bool] = reactive(False)
    loading: reactive[bool] = reactive(False)

    TICK_SECONDS = 2.0

    def __init__(
        self,
        ascii_mode: bool = False,
        motion: str | None = None,
        view: str = "overview",
        harness: str | None = None,
        client: UsageClient | None = None,
        banner: str = "",
    ) -> None:
        """``client`` replaces the shared collector as the only data source,
        and ``banner`` labels the title bar so substituted data is never
        mistaken for real usage."""
        super().__init__()
        if motion is not None and motion not in MOTION_MODES:
            raise ValueError("Unknown motion mode")
        self._initial_ascii = ascii_mode
        self.motion_mode = motion if motion is not None else load_motion()
        self.view_index = 0
        # The cache on disk belongs to the real collector, not to a stand-in.
        self._use_cache = client is None
        self._client: UsageClient = client or CollectorClient()
        self.banner = banner
        self.harness_filter = harness
        self._initial_view = view
        self._collector_pid = None
        self._collector_seen: set[str] = set()
        self._aggregate_signature = None
        self.metrics = Metrics()
        self.activity = ActivityStore()
        self._frame_timer = None
        self._last_frame_paint = 0.0
        self._pulse_until = 0.0
        self._transition_start = 0.0
        self._transition_until = 0.0
        self._suspended = False
        self._last_poll = 0.0
        self._live_error = ""
        self._preference_error = False

    # -- composition -------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static("", id="topbar")
        yield TabStrip(id="tabs")
        with ContentSwitcher(initial="overview", id="body"):
            yield Overview(id="overview")
            for view in VIEWS[1:]:
                panel = PANELS[view.key](id=view.key)
                panel.border_title = f"{view.hotkey} / {view.title.upper()}"
                yield panel
        yield SparkRail(id="rail")
        yield Footer()

    def on_mount(self) -> None:
        self.register_theme(MOCHA_THEME)
        self.theme = "mocha"
        self.ascii_mode = self._initial_ascii
        if self._use_cache:
            cached = load_cached()
            if not cached.empty:
                self.snapshot = cached
        self._frame_timer = self.set_interval(0.05, self._animate_frame, pause=True)
        self.set_interval(1.0, self._status_tick)
        self.query_one(Overview).update_activity()
        if self._initial_view != "overview":
            self._switch(next(i for i, v in enumerate(VIEWS) if v.key == self._initial_view))
        self.set_interval(self.TICK_SECONDS, self.poll_ticker)
        self.poll_ticker()
        self._sync_motion()

    def _post_to_ui(self, callback, *args) -> None:
        if not self.is_running or not self.is_mounted:
            return
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            # Textual may remove widgets between the check and dispatch.
            return

    @work(thread=True, exclusive=True, group="tail")
    def poll_ticker(self) -> None:
        """Attach to the shared collector; the terminal never reads source logs."""
        try:
            payload = self._client.snapshot()
        except Exception as exc:
            self._post_to_ui(self._collector_failed, str(exc))
            return
        self._post_to_ui(self._deliver_collector, payload)

    def _collector_failed(self, error: str) -> None:
        if not self.is_running or not self.is_mounted:
            return
        self.loading = False
        self._aggregate_signature = None
        # The last counters stopped being current; clear them rather than leave
        # the output rate frozen beside an ageing "last response".
        self.activity = SharedActivity({}, self.harness_filter)
        self._live_error = error[:160]
        self.snapshot.error = f"collector: {error[:160]}"
        self._paint_topbar()

    def _deliver_collector(self, payload: dict) -> None:
        if not self.is_running or not self.is_mounted:
            return
        aggregate, live = payload["aggregate"], payload["live"]
        pid = payload["health"]["pid"]
        initial = pid != self._collector_pid
        if initial:
            self._collector_pid = pid
            self._collector_seen.clear()
            self.query_one(Ticker).events.clear()
            self.query_one(ResponseFeed).events.clear()
        self.activity = SharedActivity(live, self.harness_filter)
        events, identities = [], set()
        for row in live.get("events", []):
            identity = str(row.get("id") or row.get("event_id") or "")
            identities.add(identity)
            if identity in self._collector_seen:
                continue
            if self.harness_filter and row["harness"] != self.harness_filter:
                continue
            events.append(
                TickEvent(
                    when=datetime.fromtimestamp(row["when"]).astimezone(),
                    harness=row["harness"],
                    model=row["model"],
                    input=row.get("input", 0),
                    output=row.get("output", 0),
                    cache_read=row.get("cache_read", 0),
                    cache_write=row.get("cache_write", 0),
                    thinking=row.get("thinking", 0),
                    seen_at=row.get("seen_at", 0),
                    event_id=identity,
                )
            )
        self._collector_seen = identities
        signature = tuple(
            aggregate.get(k)
            for k in ("fetched_at", "sections_at", "blocks_at", "error", "split_note", "hosts")
        )
        if signature != self._aggregate_signature:
            self._aggregate_signature = signature
            self.snapshot = Snapshot(
                **{k: aggregate[k] for k in Snapshot.__dataclass_fields__ if k in aggregate}
            )
        self.loading = aggregate.get("loading", False)
        self._deliver_ticks(events, live.get("quota", {}), initial, live.get("error") or "")
        self._last_poll = live.get("last_poll", 0.0)
        self._paint_topbar()

    def _deliver_ticks(
        self,
        events: list[TickEvent],
        quota: dict[str, float],
        initial: bool = False,
        warning: str = "",
    ) -> None:
        if not self.is_running or not self.is_mounted:
            return
        now = time.time()
        self._last_poll, self._live_error = now, warning
        arrivals = self.activity.ingest(events, now, initial=initial)
        self.query_one("#ticker", Ticker).add(events, quota, initial=initial)
        feed = self.query_one(ResponseFeed)
        feed.events.extend(events)
        feed.pulse_ids = {e.event_id or id(e) for e in arrivals}
        if arrivals and self.motion_mode != "off":
            self._pulse_until = time.monotonic() + (2.0 if self.motion_mode == "spectacle" else 0.6)
        if self.view_index == 0:
            self.query_one(Overview).update_activity()
            if initial:
                self.query_one(ActivityChart).progress = 1.0
        self._paint_topbar()
        self._sync_motion()

    def _status_tick(self) -> None:
        if not self.is_running or not self.is_mounted:
            return
        self._paint_topbar()
        if self.view_index == 0:
            self.query_one(Overview).update_activity()
        elif VIEWS[self.view_index].key == "ticker":
            self.query_one(Ticker).refresh()
        self._sync_motion()

    def _sync_motion(self) -> None:
        if self._frame_timer is None:
            return
        if not self.is_running or not self.is_mounted:
            self._frame_timer.pause()
            return
        now = time.monotonic()
        chart = self.query_one(ActivityChart)
        active = (
            self.motion_mode == "spectacle"
            or now < self._pulse_until
            or now < self._transition_until
            or (self.view_index == 0 and chart.progress < 1)
        )
        if self.motion_mode == "off" or self._suspended or not active:
            self._frame_timer.pause()
        else:
            self._frame_timer.resume()

    def _animate_frame(self) -> None:
        # Shutdown marks the app stopped before unmounting its child widgets.
        if not self.is_running or not self.is_mounted:
            if self._frame_timer is not None:
                self._frame_timer.pause()
            return
        if self.motion_mode == "off" or self._suspended:
            self._sync_motion()
            return
        now = time.monotonic()
        transitioning = now < self._transition_until or (
            self.view_index == 0 and self.query_one(ActivityChart).progress < 1
        )
        # Slow ambient marks need fewer paints than short response transitions.
        if (
            self.motion_mode == "spectacle"
            and not transitioning
            and now - self._last_frame_paint < 0.2
        ):
            return
        self._last_frame_paint = now
        duration = 0.45 if self.motion_mode == "spectacle" else 0.25
        progress = min(1.0, max(0.0, (now - self._transition_start) / duration))
        if self.view_index == 0:
            chart = self.query_one(ActivityChart)
            chart.progress = min(1.0, max(0.0, (now - chart.changed_at) / 0.25))
            chart.phase = now
            if chart.region.overlaps(self.screen.region):
                chart.refresh()
            # A title pulse and a fading trace; never change the numeric readings.
            strength = max(0.0, min(1.0, (self._pulse_until - now) / duration))
            for inst in self.query(Instrument):
                if inst.region.overlaps(self.screen.region):
                    inst.styles.border_title_color = blend(MOCHA["sky"], MOCHA["text"], strength)
        else:
            panel = self.query_one(f"#{VIEWS[self.view_index].key}", Panel)
            if panel.motion_progress < 1:
                panel.motion_progress = 1 - (1 - progress) ** 3
                panel.refresh()
            if self.motion_mode == "spectacle":
                tint = (math.sin(now * 1.5) + 1) * 0.15
                panel.styles.border_title_color = blend(MOCHA["sky"], MOCHA["text"], tint)
        self._sync_motion()

    def on_unmount(self) -> None:
        self._client.close()
        if self._frame_timer is not None:
            self._frame_timer.stop()

    def on_app_blur(self) -> None:
        self._suspended = True
        self._sync_motion()

    def on_app_focus(self) -> None:
        self._suspended = False
        self._sync_motion()

    def action_toggle_motion(self) -> None:
        self.motion_mode = MOTION_MODES[
            (MOTION_MODES.index(self.motion_mode) + 1) % len(MOTION_MODES)
        ]
        self._preference_error = not save_motion(self.motion_mode)
        if self.motion_mode == "off":
            self._pulse_until = self._transition_until = 0
            self.query_one(ActivityChart).progress = 1.0
            for panel in self.query(Panel):
                panel.motion_progress = 1.0
                panel.styles.border_title_color = MOCHA["sky"]
            for inst in self.query(Instrument):
                inst.styles.border_title_color = MOCHA["sky"]
        self._render_all()
        self._sync_motion()

    # -- data --------------------------------------------------------------

    @work(thread=True, exclusive=True, group="fetch")
    def refresh_data(self) -> None:
        self._post_to_ui(setattr, self, "loading", True)
        try:
            self._client.refresh()
            payload = self._client.snapshot()
        except Exception as exc:
            self._post_to_ui(self._collector_failed, str(exc))
            return
        self._post_to_ui(self._deliver_collector, payload)

    def watch_snapshot(self, snap: Snapshot) -> None:
        if snap.empty:
            if self.is_running and self.is_mounted:
                self.query_one(Overview).update_activity()
            return
        self.metrics = build_metrics(snap)
        self._render_all()

    def watch_ascii_mode(self, _: bool) -> None:
        self._render_all()

    def watch_loading(self, _: bool) -> None:
        self._paint_topbar()

    def _render_all(self) -> None:
        if not self.is_running or not self.is_mounted or self.snapshot.empty:
            self._paint_topbar()
            return
        m = self.metrics
        self.query_one(Overview).update_metrics(m, self.ascii_mode)
        for key in PANELS:
            self.query_one(f"#{key}", Panel).update_metrics(m, self.ascii_mode)
        self.query_one(SparkRail).update_metrics(m, self.ascii_mode)
        self._paint_topbar()

    def _paint_topbar(self, width: int | None = None) -> None:
        if not self.is_running or not self.is_mounted:
            return
        snap = self.snapshot
        width = self.size.width if width is None else width
        if snap.error:
            aggregate = f"[{MOCHA['yellow']}]aggregate error: {esc(snap.error[:45])}[/]"
        elif self.loading:
            aggregate = f"[{MOCHA['yellow']}]aggregates refreshing[/]"
        elif snap.empty:
            aggregate = f"[{MOCHA['yellow']}]aggregates unavailable[/]"
        else:
            col = MOCHA["yellow"] if snap.is_stale else MOCHA["overlay0"]
            aggregate = f"[{col}]aggregates {ago(snap.age)}[/]"
        live = "live feed waiting" if not self._last_poll else "live feed observing"
        if self._live_error:
            live = "live feed read error"
        elif self._last_poll and time.time() - self._last_poll > 10:
            live = "live feed delayed"
        warnings = []
        if self.metrics.unpriced_models:
            warnings.append(f"{len(self.metrics.unpriced_models)} unpriced models")
        if snap.split_note:
            warnings.append("pi family unsplit")
        warnings += [w for _, w in host_notes(snap) if w]
        if self._preference_error:
            warnings.append("preference not saved")
        if self.activity.truncated:
            warnings.append("live history incomplete")
        warning = f" [{MOCHA['yellow']}] / {' / '.join(warnings)}[/]" if warnings else ""
        strip = self.query_one(TabStrip)
        strip.index, strip.ascii_mode = self.view_index, self.ascii_mode
        strip.refresh()
        title = "BONFIRE / MISSION CONTROL" if width >= 80 else "BONFIRE / CONTROL"
        banner = (
            f"[b {MOCHA['crust']} on {MOCHA['yellow']}] {self.banner} [/]  " if self.banner else ""
        )
        top = (
            f"[b {MOCHA['sky']}]{title}[/]  {banner}"
            f"[{MOCHA['overlay1']}]{VIEWS[self.view_index].title}[/]  "
            f"[{MOCHA['sky']}]M:{self.motion_mode}[/]"
        )
        if width < 80:
            bottom = f"{aggregate} / [{MOCHA['overlay1']}]{live.replace('live feed ', 'feed ')}[/]"
            if warnings:
                bottom += f"\n[{MOCHA['yellow']}]{' / '.join(warnings)}[/]"
        else:
            bottom = f"{aggregate}  /  [{MOCHA['overlay1']}]{live}[/]{warning}"
        self.query_one("#topbar", Static).update(top + "\n" + bottom)

    # -- actions -----------------------------------------------------------

    def action_refresh(self) -> None:
        self.refresh_data()

    def action_toggle_ascii(self) -> None:
        self.ascii_mode = not self.ascii_mode

    def action_next_view(self) -> None:
        self._switch((self.view_index + 1) % len(VIEWS))

    def action_prev_view(self) -> None:
        self._switch((self.view_index - 1) % len(VIEWS))

    def action_jump(self, index: int) -> None:
        if 0 <= index < len(VIEWS):
            self._switch(index)

    def on_resize(self, event) -> None:
        # App.size can still describe the previous frame during resize dispatch.
        self._paint_topbar(event.size.width)

    def _switch(self, index: int) -> None:
        self.view_index = index
        self.query_one(ContentSwitcher).current = VIEWS[index].key
        self._transition_start = time.monotonic()
        self._transition_until = self._transition_start + (
            0.45 if self.motion_mode == "spectacle" else 0.25
        )
        if index:
            panel = self.query_one(f"#{VIEWS[index].key}", Panel)
            panel.motion_progress = 1.0 if self.motion_mode == "off" else 0.0
            panel.refresh()
        else:
            self.query_one(Overview).update_activity()
        self.query_one(f"#{VIEWS[index].key}").focus()
        self._paint_topbar()
        self._sync_motion()
