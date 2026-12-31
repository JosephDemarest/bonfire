"""Palette, per-harness colours and glyphs."""

from __future__ import annotations

import zlib

MOCHA = {
    "base": "#09111e",
    "mantle": "#0d1929",
    "crust": "#060d17",
    "surface0": "#15283b",
    "surface1": "#233d52",
    "surface2": "#36566b",
    "overlay0": "#8098ac",
    "overlay1": "#9bb0c0",
    "overlay2": "#b9cbd8",
    "subtext0": "#b0c4d6",
    "subtext1": "#c9dce9",
    "text": "#e0eef7",
    "blue": "#89b4fa",
    "lavender": "#b4befe",
    "sapphire": "#74c7ec",
    "sky": "#63d8f2",
    "teal": "#63dfce",
    "green": "#9ed6a0",
    "yellow": "#f9e2af",
    "peach": "#fab387",
    "maroon": "#eba0ac",
    "red": "#f38ba8",
    "mauve": "#cba6f7",
    "pink": "#f5c2e7",
    "flamingo": "#f2cdcd",
    "rosewater": "#f5e0dc",
}

MODEL_PALETTE = [
    MOCHA["peach"],
    MOCHA["blue"],
    MOCHA["green"],
    MOCHA["mauve"],
    MOCHA["yellow"],
    MOCHA["sky"],
    MOCHA["pink"],
    MOCHA["teal"],
    MOCHA["maroon"],
    MOCHA["lavender"],
    MOCHA["sapphire"],
    MOCHA["flamingo"],
]

AGENT_COLOR = {
    "claude": MOCHA["peach"],
    "codex": MOCHA["green"],
    "omp": MOCHA["mauve"],
    "ompx": MOCHA["lavender"],
    "pi": MOCHA["sky"],
    "hermes": MOCHA["maroon"],
    "antigravity": MOCHA["teal"],
    "all": MOCHA["text"],
}

_FALLBACK_COLORS = [MOCHA["teal"], MOCHA["yellow"], MOCHA["pink"], MOCHA["sapphire"]]


def agent_color(name: str) -> str:
    if name in AGENT_COLOR:
        return AGENT_COLOR[name]
    # crc32, not hash(): str hashing is salted per process, so an unlisted
    # harness would pick a different colour on every launch.
    return _FALLBACK_COLORS[zlib.crc32(name.encode()) % len(_FALLBACK_COLORS)]


# Nerd Font glyphs (FontAwesome range - stable across NF v2 and v3), with an
# ASCII column for terminals without a patched font.
GLYPHS = {
    "fire": ("\uf06d", "*"),
    "spark": ("\uf0e7", "!"),
    "clock": ("\uf017", "@"),
    "chart": ("\uf201", "~"),
    "calendar": ("\uf073", "#"),
    "cloud": ("\uf0c2", "="),
    "scale": ("\uf24e", "%"),
    "bulb": ("\uf0eb", "?"),
    "history": ("\uf1da", "<"),
    "gauge": ("\uf0e4", ">"),
    "dot": ("\u25cf", "o"),
    "up": ("\u25b2", "^"),
    "down": ("\u25bc", "v"),
    "flat": ("\u2500", "-"),
}

SPARK_CHARS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
BAR_FULL = "\u2588"
BAR_EMPTY = "\u2591"


def glyph(key: str, ascii_mode: bool) -> str:
    nf, plain = GLYPHS[key]
    return plain if ascii_mode else nf


def ascii_marks(text: str) -> str:
    return text.translate(
        str.maketrans(
            {
                "─": "-",
                "│": "|",
                "┆": ":",
                "•": "*",
                "●": "*",
                "·": ".",
                "→": ">",
                "←": "<",
                "▲": "^",
                "▼": "v",
                "…": ".",
                "×": "x",
                "█": "#",
                "░": ".",
                "▁": "_",
                "▂": ".",
                "▃": ":",
                "▄": "-",
                "▅": "=",
                "▆": "+",
                "▇": "*",
                "╱": "/",
                "╲": "\\",
            }
        )
    )


def blend(c1: str, c2: str, t: float) -> str:
    """Linear blend between two #rrggbb colours, t in [0, 1]."""
    t = max(0.0, min(1.0, t))
    a = [int(c1[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def heat_ramp() -> list[str]:
    """Five intensity steps, plus the 'nothing happened' colour at index 0."""
    bright = MOCHA["sky"]
    return [
        MOCHA["surface0"],
        blend(MOCHA["surface1"], bright, 0.30),
        blend(MOCHA["surface1"], bright, 0.60),
        blend(MOCHA["surface1"], bright, 0.85),
        bright,
        MOCHA["red"],
    ]
