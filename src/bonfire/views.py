"""The eleven views, in tab order, with their labels and jump keys."""

from __future__ import annotations

from typing import NamedTuple


class View(NamedTuple):
    key: str
    title: str
    # Full titles are far too long to sit eleven-across in the tab strip.
    label: str
    # Textual's name for the direct-jump key. Nine digits is two short of
    # eleven views, so 0 and minus carry the tail.
    jump: str

    @property
    def hotkey(self) -> str:
        """The jump key as printed on a keyboard."""
        return "-" if self.jump == "minus" else self.jump


VIEWS: tuple[View, ...] = (
    View("overview", "Overview", "overview", "1"),
    View("burn", "Live burn", "burn", "2"),
    View("ticker", "Live ticker", "ticker", "3"),
    View("totals", "Token totals", "totals", "4"),
    View("heatmap", "Calendar heatmap", "calendar", "5"),
    View("race", "Harness race + treemap", "harnesses", "6"),
    View("cache", "Cache leverage", "cache", "7"),
    View("efficiency", "Efficiency leaderboard", "efficiency", "8"),
    View("rhythm", "Work rhythm", "rhythm", "9"),
    View("river", "Model migration", "models", "0"),
    View("thinking", "Thinking share", "thinking", "minus"),
)
