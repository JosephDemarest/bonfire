# /// script
# requires-python = ">=3.11"
# dependencies = ["bonfire", "fonttools[woff]>=4.55", "pillow>=11"]
#
# [tool.uv.sources]
# bonfire = { path = ".." }
# ///
"""Regenerate the README images from the synthetic demo data.

    uv run scripts/screenshots.py --font path/to/a/NerdFontMono-Regular.ttf

Drives the real app headless through ``DemoClient``, so no session log, cache or
ccusage run is involved. Each view becomes an SVG with the few glyphs it uses
embedded, so it renders the same everywhere, and a 2x PNG when a Chromium-based
browser is available.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from PIL import Image

from bonfire.app import Bonfire
from bonfire.demo import DemoClient
from bonfire.views import VIEWS

ASSETS = Path(__file__).resolve().parents[1] / "docs" / "assets"
SIZES = {"overview": (168, 46), "ticker": (150, 40), "cache": (150, 26), "thinking": (150, 22)}
DEFAULT_SIZE = (150, 42)
FAMILY = "BonfireMono"
BROWSERS = (
    "google-chrome",
    "chromium",
    "chrome",
    "msedge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


async def capture(view: str) -> str:
    app = Bonfire(motion="lively", view=view, client=DemoClient(), banner="DEMO DATA")
    async with app.run_test(size=SIZES.get(view, DEFAULT_SIZE)) as pilot:
        deadline = time.monotonic() + 10
        while app.snapshot.empty or not app.activity.harnesses:
            if time.monotonic() > deadline:
                raise TimeoutError("the demo collector delivered nothing")
            await pilot.pause(0.05)
        await pilot.pause(1.0)  # let entry transitions settle
        return app.export_screenshot(title="bonfire")


def embed_font(svg: str, font_path: Path) -> str:
    """Swap Rich's web fonts for a subset holding only the characters used."""
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m[1])), "".join(re.findall(r">([^<]*)<", svg)))
    options = subset.Options(flavor="woff2", layout_features=[], notdef_outline=True)
    subsetter = subset.Subsetter(options)
    subsetter.populate(text=text)
    font = TTFont(font_path)
    subsetter.subset(font)
    font.flavor = "woff2"
    buffer = io.BytesIO()
    font.save(buffer)
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    face = (
        f'@font-face {{ font-family: "{FAMILY}"; '
        f'src: url("data:font/woff2;base64,{data}") format("woff2"); }}'
    )
    svg = re.sub(r"@font-face\s*\{.*?\}\s*", "", svg, flags=re.S)
    svg = svg.replace("<style>", f"<style>\n    {face}\n", 1)
    svg = re.sub(r"font-family:\s*Fira Code", f"font-family: {FAMILY}", svg)
    # Stretch glyphs to the cell instead of adding space between them, which
    # would leave hairline seams through every bar.
    return svg.replace("textLength=", 'lengthAdjust="spacingAndGlyphs" textLength=')


def rasterize(svg_path: Path, browser: str, scale: int) -> Path:
    match = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg_path.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError(f"{svg_path.name} has no viewBox")
    width, height = (round(float(n)) for n in match.groups())
    png = svg_path.with_suffix(".png")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        page = Path(profile) / "page.html"
        page.write_text(
            "<style>body{margin:0}img{display:block;width:100vw}</style>"
            f'<img src="{svg_path.as_uri()}">',
            encoding="utf-8",
        )
        subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--allow-file-access-from-files",
                "--default-background-color=00000000",
                f"--user-data-dir={profile}",
                f"--force-device-scale-factor={scale}",
                f"--window-size={width},{height}",
                "--virtual-time-budget=2000",
                f"--screenshot={png}",
                page.as_uri(),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    # Flat terminal colours survive a palette, at about a third of the size.
    with Image.open(png) as image:
        image.quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(png, optimize=True)
    return png


def main() -> None:
    parser = argparse.ArgumentParser(description="Regenerate the README images from the demo data.")
    parser.add_argument("views", nargs="*", help="views to render (default: all)")
    parser.add_argument("--font", type=Path, required=True, help="a Nerd Font Mono .ttf")
    parser.add_argument("--browser", help="Chromium-based browser used for the PNGs")
    parser.add_argument("--scale", type=int, default=2, help="PNG pixels per SVG unit")
    args = parser.parse_args()
    known = [view.key for view in VIEWS]
    if unknown := set(args.views) - set(known):
        parser.error(f"unknown views: {', '.join(sorted(unknown))}")
    browser = args.browser or next(filter(None, map(shutil.which, BROWSERS)), None)

    ASSETS.mkdir(parents=True, exist_ok=True)
    for key in args.views or known:
        path = ASSETS / f"{key}.svg"
        svg = embed_font(asyncio.run(capture(key)), args.font)
        path.write_text(svg, encoding="utf-8", newline="\n")
        outputs = [path] + ([rasterize(path, browser, args.scale)] if browser else [])
        print("  ".join(f"{p.name} {p.stat().st_size // 1024} KB" for p in outputs))


if __name__ == "__main__":
    main()
