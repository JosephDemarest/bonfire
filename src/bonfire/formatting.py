"""Number, time and model-name formatting shared by the collector and the UI.

Standard library only: the background collector imports this module too.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime


def compact(n: float) -> str:
    for unit, size in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:,.0f}"


def column(names: Iterable[str], floor: int) -> int:
    """Width of a name column: the longest name, but never under ``floor``.

    Harness names are open-ended, and one name wider than a hard-coded column
    pushes every number after it out of line.
    """
    return max([floor, *map(len, names)])


def money(v: float) -> str:
    if v >= 10_000:
        return f"${v:,.0f}"
    if v >= 100:
        return f"${v:,.1f}"
    return f"${v:,.2f}"


def ago(seconds: float) -> str:
    if seconds == float("inf"):
        return "never"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    return f"{int(seconds // 3600)}h ago"


def split_tag(name: str) -> tuple[str, str]:
    """Split "[ompx] gpt-5.6-sol" into ("ompx", "gpt-5.6-sol").

    ccusage tags every pi-family model "[pi] ..."; the split rewrites that tag
    to the harness that actually ran it. Untagged names come back with an
    empty tag.
    """
    if name.startswith("["):
        end = name.find("] ")
        if end > 0:
            return name[1:end], name[end + 2 :]
    return "", name


def short_model(name: str) -> str:
    """Compact display name that still says which harness ran it.

    Dropping the tag would make "[ompx] gpt-5.6-sol" and Codex's own
    "gpt-5.6-sol" render identically, which is wrong - they are different
    harnesses at different effective rates. omp and ompx run the same models
    as each other too, so the tag has to survive here.
    """
    tag, rest = split_tag(name)
    return f"{tag}·{rest}" if tag else rest.replace("claude-", "")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None
