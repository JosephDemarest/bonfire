"""Plain helpers for reading what a terminal would actually show."""

from __future__ import annotations

from datetime import UTC, datetime

from rich.console import Console
from rich.text import Text

from bonfire.app import Bonfire
from bonfire.tailer import TickEvent


def visible(markup: object) -> str:
    """The text a terminal actually shows - no colour codes, no bold escapes.

    Console(no_color=True) drops colour but still emits bold, which adds eight
    characters per [b] pair and makes a width check read about 11 columns wider
    than the line really is. Anything asserting "this fits in N columns" has to
    measure this, not that.
    """
    return Text.from_markup(str(markup)).plain


def plain(markup: object) -> str:
    """Render Rich markup through a console, as the app would."""
    console = Console(width=400, no_color=True, legacy_windows=False)
    with console.capture() as capture:
        console.print(str(markup), end="", highlight=False, soft_wrap=True)
    return capture.get()


class OfflineBonfire(Bonfire):
    """The real app with collection switched off and animation frames counted."""

    frame_calls = 0

    def refresh_data(self) -> None:  # type: ignore[override]
        pass

    def poll_ticker(self) -> None:  # type: ignore[override]
        pass

    def _animate_frame(self) -> None:
        self.frame_calls += 1
        super()._animate_frame()


def deliver(app: Bonfire, events: list[TickEvent], *, initial: bool = False) -> None:
    app._deliver_ticks(events, {"codex": 42.5}, initial=initial)


def screen_lines(app: Bonfire) -> list:
    """The composed terminal strips, including scroll offsets and chrome."""
    return app.screen._compositor.render_strips()


PROFILES = (
    ("claude", "claude-opus-5-5"),
    ("codex", "gpt-6-astra"),
    ("ompx", "gpt-5.6-sol"),
    ("omp", "deepseek-v4-flash"),
)


def _event(index: int, when: float, output: int, tag: str) -> TickEvent:
    harness, model = PROFILES[index % len(PROFILES)]
    return TickEvent(
        when=datetime.fromtimestamp(when, UTC),
        harness=harness,
        model=model,
        input=300 + index,
        output=output,
        cache_read=5000 + index * 50,
        thinking=output // 2 if harness == "codex" else 0,
        seen_at=when,
        event_id=f"test:{tag}:{index}",
    )


def steady_events(anchor: float) -> list[TickEvent]:
    """Sixty responses spread over the five minutes before ``anchor``."""
    return [
        _event(i, anchor + min(-0.05, -295 + i * 4.85), 85 + (i * 71) % 950, f"steady:{anchor}")
        for i in range(60)
    ]


def burst_events(anchor: float, count: int) -> list[TickEvent]:
    """``count`` responses in the last moments before ``anchor``, oldest first."""
    return [
        _event(
            i, anchor - 0.05 - (count - i - 1) * 0.002, 100 + (i * 233) % 1800, f"burst:{anchor}"
        )
        for i in range(count)
    ]
