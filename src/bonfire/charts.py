"""Terminal drawing primitives that emit Rich markup.

Nothing here knows about usage data or mounts a widget, so every function can
be tested on plain values.
"""

from __future__ import annotations

from collections.abc import Sequence

from rich.markup import escape as esc

from bonfire.theme import BAR_EMPTY, BAR_FULL, MOCHA, SPARK_CHARS


def sparkline(values: Sequence[float], ascii_mode: bool = False) -> str:
    """Render a series as one row of block characters, scaled 0..max.

    Zero days get the lowest character rather than a blank, so the line keeps a
    continuous baseline and a sparse agent reads as quiet rather than missing.
    Buckets floor, which maps a linear ramp onto the ramp of characters exactly.
    """
    if not values:
        return ""
    chars = ".:-=+*#%" if ascii_mode else SPARK_CHARS
    peak = max(values)
    if peak <= 0:
        return chars[0] * len(values)
    top = len(chars) - 1
    return "".join(chars[0] if v <= 0 else chars[min(int(v / peak * top), top)] for v in values)


def sparkline_markup(values: Sequence[float], color: str, ascii_mode: bool = False) -> str:
    """Sparkline where the zero baseline recedes and real activity pops.

    Without this the eye reads a long flat baseline as data. Dimming it makes
    the same glyph say 'nothing happened here' without losing the track.
    """
    line = sparkline(values, ascii_mode)
    if not line:
        return ""
    out, run, run_zero = [], [], values[0] <= 0
    for ch, v in zip(line, values):
        is_zero = v <= 0
        if is_zero != run_zero:
            out.append(f"[{MOCHA['surface2'] if run_zero else color}]{''.join(run)}[/]")
            run, run_zero = [], is_zero
        run.append(ch)
    out.append(f"[{MOCHA['surface2'] if run_zero else color}]{''.join(run)}[/]")
    return "".join(out)


def bar(fraction: float, width: int) -> tuple[str, str]:
    """Return (filled, empty) separately so each can carry its own colour.

    Colouring the whole bar one shade made every harness look full-width: the
    shaded empty character is dense enough to read as fill.
    """
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    return BAR_FULL * filled, BAR_EMPTY * (width - filled)


def quantile_buckets(values: list[float], levels: int) -> list[float]:
    """Cut points that spread skewed spend across the ramp.

    Fixed fractions of the maximum would put almost every day in the bottom
    bucket: one outlier day compresses everything else to nothing.
    """
    live = sorted(v for v in values if v > 0)
    if not live:
        return []
    return [live[min(int(len(live) * (i + 1) / levels), len(live) - 1)] for i in range(levels - 1)]


def bucket_of(value: float, cuts: list[float]) -> int:
    if value <= 0:
        return 0
    for i, c in enumerate(cuts):
        if value <= c:
            return i + 1
    return len(cuts) + 1


class Canvas:
    """A grid of background-coloured cells that renders to Rich markup.

    Runs of the same colour collapse into one span, which keeps the emitted
    markup small enough for Textual to lay out a full-year heatmap cheaply.
    """

    def __init__(self, width: int, height: int) -> None:
        self.w, self.h = width, height
        # Every cell is (background, character, foreground).
        self.cells: list[list[tuple[str, str, str]]] = [
            [("", " ", "") for _ in range(width)] for _ in range(height)
        ]

    def fill(self, x: int, y: int, w: int, h: int, color: str) -> None:
        for row in range(max(0, y), min(self.h, y + h)):
            for col in range(max(0, x), min(self.w, x + w)):
                self.cells[row][col] = (color, " ", "")

    def text(self, x: int, y: int, s: str, fg: str = "") -> None:
        """Overlay text, keeping whatever background is already there."""
        if not (0 <= y < self.h):
            return
        for i, ch in enumerate(s):
            col = x + i
            if 0 <= col < self.w:
                bg = self.cells[y][col][0]
                self.cells[y][col] = (bg, ch, fg)

    def render(self) -> str:
        lines = []
        for row in self.cells:
            out: list[str] = []
            run: list[str] = []
            run_bg = run_fg = None
            for bg, ch, fg in row:
                if bg != run_bg or fg != run_fg:
                    if run:
                        out.append(cell_span("".join(run), run_bg, run_fg))
                    run, run_bg, run_fg = [], bg, fg
                run.append(ch)
            if run:
                out.append(cell_span("".join(run), run_bg, run_fg))
            lines.append("".join(out))
        return "\n".join(lines)


def cell_span(text: str, bg: str | None, fg: str | None) -> str:
    # Cell content is escaped: model names like "[pi] gpt-5.6-sol" would
    # otherwise be parsed as a Rich style tag and silently vanish.
    text = esc(text)
    if not bg and not fg:
        return text
    style = " ".join(p for p in (fg, f"on {bg}" if bg else "") if p)
    return f"[{style}]{text}[/]"


def squarify(
    values: list[float], x: float, y: float, w: float, h: float
) -> list[tuple[float, float, float, float]]:
    """Squarified treemap layout - rectangles that stay close to square.

    Plain slice-and-dice produces slivers that are unreadable at terminal
    resolution; this is the Bruls/Huizing/van Wijk algorithm.
    """
    rects: list[tuple[float, float, float, float]] = []
    if not values or w <= 0 or h <= 0:
        return rects
    total = sum(values)
    if total <= 0:
        return rects
    scaled = [v * w * h / total for v in values]

    def worst(row: list[float], side: float) -> float:
        s = sum(row)
        if s <= 0 or side <= 0:
            return float("inf")
        hi, lo = max(row), min(row)
        return max(side * side * hi / (s * s), (s * s) / (side * side * lo))

    def layout(
        row: list[float], x: float, y: float, w: float, h: float
    ) -> tuple[float, float, float, float]:
        s = sum(row)
        if w >= h:  # place the row as a column on the left
            rw = s / h if h else 0
            oy = y
            for v in row:
                rh = (v / s * h) if s else 0
                rects.append((x, oy, rw, rh))
                oy += rh
            return x + rw, y, w - rw, h
        rh = s / w if w else 0
        ox = x
        for v in row:
            rw = (v / s * w) if s else 0
            rects.append((ox, y, rw, rh))
            ox += rw
        return x, y + rh, w, h - rh

    row: list[float] = []
    for v in scaled:
        side = min(w, h)
        if row and worst([*row, v], side) > worst(row, side):
            x, y, w, h = layout(row, x, y, w, h)
            row = []
        row.append(v)
    if row:
        layout(row, x, y, w, h)
    return rects
