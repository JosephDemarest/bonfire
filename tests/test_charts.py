"""Drawing primitives on plain values."""

import unicodedata

from bonfire.charts import (
    Canvas,
    bar,
    bucket_of,
    quantile_buckets,
    sparkline,
    sparkline_markup,
    squarify,
)
from bonfire.formatting import compact, money
from bonfire.theme import BAR_EMPTY, BAR_FULL, GLYPHS, MOCHA, SPARK_CHARS, blend, heat_ramp


def test_glyphs_sparklines_and_bars() -> None:
    pua = 0
    for key, (nf, plain) in GLYPHS.items():
        assert len(plain) == 1 and 32 < ord(plain) < 127, (
            f"{key}: ascii variant is 1 printable ASCII char"
        )
        if 0xE000 <= ord(nf) <= 0xF8FF:
            pua += 1
        else:
            # Non-PUA glyphs must be ordinary assigned Unicode, not made up.
            assert bool(unicodedata.name(nf, "")), f"{key}: non-PUA glyph is assigned Unicode"

    assert sparkline([1, 2, 3, 4, 5, 6, 7, 8]) == SPARK_CHARS, "sparkline maps a ramp monotonically"
    assert sparkline([0, 5]) == SPARK_CHARS[0] + SPARK_CHARS[-1], (
        "sparkline keeps a baseline on zero days"
    )
    assert sparkline([0, 0, 0]) == SPARK_CHARS[0] * 3, (
        "sparkline handles an all-zero series without dividing by zero"
    )
    assert sparkline([0, 900])[0] == sparkline([0, 0])[0], (
        "a zero renders the same in a busy series as an idle one"
    )
    assert all(len(sparkline(v)) == len(v) for v in ([0], [0, 0], [1, 0, 3], [5] * 30)), (
        "sparkline length always equals input length"
    )

    markup = sparkline_markup([0, 0, 7], MOCHA["peach"])
    assert MOCHA["surface2"] in markup and MOCHA["peach"] in markup, (
        "markup dims the zero run and colours the active one"
    )
    assert sum(markup.count(c) for c in SPARK_CHARS) == 3, "markup keeps every glyph"

    assert bar(5.0, 10) == (BAR_FULL * 10, ""), "bar clamps above 1.0"
    assert bar(-1.0, 10) == ("", BAR_EMPTY * 10), "bar clamps below 0.0"
    assert bar(0.5, 10) == (BAR_FULL * 5, BAR_EMPTY * 5), "bar halves cleanly"
    assert all(len("".join(bar(f / 20, 17))) == 17 for f in range(21)), (
        "bar parts always total the requested width"
    )
    assert compact(2.83e9) == "2.8B", "compact scales to B"
    assert money(1.5) == "$1.50", "money uses cents when small"


def test_heatmap_bucketing(metrics) -> None:
    ramp = heat_ramp()
    cuts = quantile_buckets(list(metrics.by_day.values()), len(ramp) - 1)
    assert len(ramp) == 6, "ramp has an empty level plus five active ones"
    assert cuts == sorted(cuts), "cut points are non-decreasing"
    assert bucket_of(0.0, cuts) == 0, "zero always lands in the empty bucket"
    assert all(0 <= bucket_of(v, cuts) < len(ramp) for v in metrics.by_day.values()), (
        "every bucket index is inside the ramp"
    )
    assert all(
        bucket_of(a, cuts) <= bucket_of(b, cuts)
        for a, b in zip(sorted(metrics.by_day.values()), sorted(metrics.by_day.values())[1:])
    ), "bucketing is monotonic in value"
    assert bucket_of(max(metrics.by_day.values()), cuts) == len(ramp) - 1, (
        "the biggest day gets the hottest bucket"
    )
    assert len({bucket_of(v, cuts) for v in metrics.by_day.values() if v > 0}) >= 4, (
        "quantiles spread days across every active level"
    )
    assert quantile_buckets([], 5) == [] and bucket_of(1.0, []) == 1, (
        "empty input does not crash the bucketer"
    )


def test_squarified_treemap() -> None:
    W, H = 120.0, 30.0
    vals = [50.0, 25.0, 12.0, 8.0, 3.0, 2.0]
    rects = squarify(vals, 0, 0, W, H)
    assert len(rects) == len(vals), "one rectangle per value"
    area = sum(w * h for _, _, w, h in rects)
    assert abs(area - W * H) < 1.0, "rectangles tile the whole canvas"

    total = sum(vals)
    errs = [abs((w * h) / (W * H) - v / total) for (_, _, w, h), v in zip(rects, vals)]
    assert max(errs) < 1e-6, "each area is proportional to its value"
    assert all(
        x >= -1e-9 and y >= -1e-9 and x + w <= W + 1e-6 and y + h <= H + 1e-6
        for x, y, w, h in rects
    ), "nothing escapes the canvas"

    aspects = [max(w / h, h / w) for _, _, w, h in rects if w > 0 and h > 0]
    assert max(aspects) < 12.0, "aspect ratios stay readable (squarified, not sliced)"
    assert (
        squarify([], 0, 0, 10, 10) == []
        and squarify([1], 0, 0, 0, 10) == []
        and squarify([0, 0], 0, 0, 10, 10) == []
    ), "degenerate inputs return nothing rather than dividing by zero"


def test_canvas() -> None:
    c = Canvas(10, 3)
    c.fill(0, 0, 5, 2, "#ff0000")
    c.text(1, 0, "hi", "#000000")
    out = c.render().split("\n")
    assert len(out) == 3, "canvas renders one line per row"
    assert "#ff0000" in out[0], "fill colour reaches the markup"
    assert "hi" in out[0] and "on #ff0000" in out[0], "text overlays without losing the background"
    assert out[2].strip() == "", "untouched rows carry no styling"
    assert "x" not in Canvas(3, 1).render(), "text clipped at the right edge does not wrap"
    c2 = Canvas(4, 1)
    c2.text(2, 0, "abcd")
    assert c2.render().replace(" ", "") == "ab", "out-of-range text is dropped, not wrapped"


def test_colour_blending() -> None:
    assert blend("#102030", "#ffffff", 0) == "#102030", "t=0 returns the first colour"
    assert blend("#102030", "#ffffff", 1) == "#ffffff", "t=1 returns the second colour"
    assert blend("#000000", "#ffffff", 0.5) == "#808080", "midpoint is the average"
    assert (
        blend("#000000", "#ffffff", 5) == "#ffffff" and blend("#000000", "#ffffff", -5) == "#000000"
    ), "t is clamped"
    ramp = heat_ramp()
    assert all(len(c) == 7 and c[0] == "#" and int(c[1:], 16) >= 0 for c in ramp), (
        "ramp entries are all valid hex"
    )
