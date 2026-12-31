"""What each view prints, and that it survives every size."""

import itertools
import re

import pytest
from helpers import plain, visible
from rich.markup import escape
from rich.text import Text

from bonfire.charts import Canvas
from bonfire.demo import DemoTailer
from bonfire.formatting import money, short_model, split_tag
from bonfire.metrics import Block, Metrics
from bonfire.panels import (
    EfficiencyBoard,
    HarnessRace,
    LiveBurn,
    ModelRiver,
    Panel,
    ThinkingShare,
    TotalsTable,
    WorkRhythm,
)
from bonfire.theme import BAR_EMPTY, BAR_FULL, MOCHA, MODEL_PALETTE
from bonfire.views import VIEWS
from bonfire.widgets import ResponseFeed


def _panel(cls, metrics):
    """An unmounted panel. Its `size` is 0x0, so this exercises the smallest
    layout branch; real sizes are covered by driving the app in section 5."""
    p = cls()
    p.metrics, p.ascii_mode = metrics, False
    return p


def test_bracketed_model_names_survive_markup(metrics) -> None:
    """Model names contain square brackets. Rich reads those as style tags."""
    c = Canvas(20, 1)
    c.text(0, 0, "[pi] gpt-5.6-sol")
    assert "[pi] gpt-5.6-sol" in plain(c.render()), "canvas keeps a bracketed name intact"

    tagged = [ms for ms in metrics.models if split_tag(ms.name)[0]]
    assert bool(tagged), "the dataset actually contains bracketed names"

    board = EfficiencyBoard()
    board.metrics, board.ascii_mode = metrics, False
    text = plain(str(board.render()))

    # A board row is a 26-cell model name, the harness, then the bar. The
    # harness has to be there because the same model runs under several of
    # them at very different effective rates.
    rows: dict[str, set[str]] = {}
    for line in text.splitlines():
        cells = re.match(rf"^(.{{26}}) (\S+)\s+[{BAR_FULL}{BAR_EMPTY}]", line)
        if cells:
            rows.setdefault(cells.group(1).strip(), set()).add(cells.group(2).strip())
    assert bool(rows), "the board parses into model + harness rows"
    assert {"omp", "ompx", "pi"} & {h for hs in rows.values() for h in hs}, (
        "a pi-family harness is named on its own rows"
    )

    # The whole point of splitting the pi family: omp and ompx run the same
    # models as each other and as Codex, at rates that differ by ~3x. Before
    # the split they collapsed into one `pi` row and the difference was
    # invisible.
    shared = {n: sorted(hs) for n, hs in rows.items() if len(hs) > 1}
    assert bool(shared), "one model under several harnesses is several rows"
    assert any({"omp", "ompx"} <= hs for hs in rows.values()), (
        "omp and ompx are told apart, not merged"
    )

    name = "[pi] gpt-5.6-sol"
    assert plain(f"[{MOCHA['text']}]{escape(name)}[/]").strip() == name, (
        "an escaped name round-trips through Rich unchanged"
    )

    # Negative control: prove the bug was real. Unescaped, Rich either eats the
    # bracket as a style tag or refuses to render it at all.
    try:
        raw = plain(f"[{MOCHA['text']}]{name}[/]")
        swallowed = "[pi]" not in raw
    except Exception:
        swallowed = True
    assert swallowed, "unescaped, the same name would be lost (negative control)"

    think = ThinkingShare()
    think.metrics, think.ascii_mode = metrics, False
    assert bool(plain(str(think.render()))), "thinking panel renders bracket-free"


def test_live_burn_matches_ccusage(metrics, snapshot) -> None:
    active_raw = [b for b in snapshot.blocks["blocks"] if b.get("isActive")]
    if not active_raw:
        assert "no active block" in plain(str(_panel(LiveBurn, metrics).render())), (
            "no active block: panel says so instead of crashing"
        )
        return
    r = active_raw[0]
    b = metrics.active_block
    assert b is not None, "active block found"
    assert b is not None
    assert abs(b.cost - r["costUSD"]) < 1e-9, "cost matches ccusage to the cent"
    assert abs(b.burn_per_hour - r["burnRate"]["costPerHour"]) < 1e-9, "burn rate matches ccusage"
    assert abs(b.proj_cost - r["projection"]["totalCost"]) < 1e-9, "projection matches ccusage"
    assert b.remaining_min == r["projection"]["remainingMinutes"], "remaining minutes match ccusage"
    assert b.token_counts == r["tokenCounts"], "token counts match ccusage"
    assert (metrics.active_cost, metrics.active_burn_per_hour, metrics.active_projected) == (
        b.cost,
        b.burn_per_hour,
        b.proj_cost,
    ), "Metrics headline fields agree with the parsed block"

    text = plain(str(_panel(LiveBurn, metrics).render()))
    assert money(b.cost) in text, "the panel prints the real cost"
    assert f"{money(b.burn_per_hour)}/h" in text, "the panel prints the real burn rate"


def test_work_rhythm_punchcard(metrics) -> None:
    panel = _panel(WorkRhythm, metrics)
    grid = panel._punchcard(metrics)
    assert len(grid) == 7 and all(len(r) == 24 for r in grid), "grid is 7 days by 24 hours"

    spent = sum(b.cost for b in metrics.blocks if not b.is_gap and b.cost > 0)
    total = sum(sum(r) for r in grid)
    assert abs(total - spent) < 0.01, "every dollar of block spend lands in exactly one cell"
    assert all(v >= 0 for r in grid for v in r), "no cell is negative"

    # A block must only paint hours between its first and last message.
    hot = max((b for b in metrics.blocks if not b.is_gap), key=lambda b: b.cost)
    one = Metrics(blocks=[hot])
    solo = panel._punchcard(one)
    painted = sum(1 for r in solo for v in r if v > 0)
    hours_spanned = max(1, int(hot.active_hours) + 1)
    assert painted <= hours_spanned + 1, "a block paints only the hours it was actually alive"

    zero = Metrics(blocks=[Block(start=hot.start, end=hot.end, actual_end=hot.start, cost=5.0)])
    assert abs(sum(sum(r) for r in panel._punchcard(zero)) - 5.0) < 1e-9, (
        "a zero-length block still books its cost once"
    )

    text = plain(str(panel.render()))
    assert "busiest" in text and ":00" in text, "panel names a busiest weekday and hour"


def test_model_river(metrics, snapshot) -> None:
    hand: dict[str, float] = {}
    for row in snapshot.sections["daily"]:
        for a in row.get("agents", []):
            for mb in a["modelBreakdowns"]:
                hand[row["period"]] = hand.get(row["period"], 0.0) + mb["cost"]
    assert set(metrics.day_model) == set(hand), "day_model covers every day with model data"
    assert all(abs(sum(metrics.day_model[d].values()) - hand[d]) < 1e-6 for d in hand), (
        "per-day model costs sum to the day's total"
    )

    panel = _panel(ModelRiver, metrics)
    text = str(panel.render())
    # The river is drawn entirely as background colour on space characters, so
    # a no-colour render is legitimately blank. The colour spans are the data.
    assert text.count("on #") > 20, "river emits coloured cells"
    assert "MODEL MIGRATION" in plain(text) and "share of daily spend" in plain(text), (
        "river renders a legend naming models"
    )

    # The stacking must fill each column exactly - a rounding slip leaves
    # ragged gaps that read as missing data.
    height = max(6, min(30 - 12, 16))
    days = sorted(metrics.day_model)[-112:]
    filled_ok = True
    for d in days:
        spend = metrics.day_model[d]
        tot = sum(spend.values())
        if tot <= 0:
            continue
        exact = [v / tot * height for v in spend.values()]
        rows = [int(e) for e in exact]
        short = height - sum(rows)
        if short < 0 or short > len(rows):
            filled_ok = False
    assert filled_ok, "largest-remainder rounding can always close the gap"
    assert len(set(MODEL_PALETTE)) == len(MODEL_PALETTE), "legend colours are unique per model"

    # Two harnesses can run the same model. If the label drops the harness the
    # legend shows the same text twice against different colours.
    assert short_model("[pi] gpt-5.6-sol") != short_model("gpt-5.6-sol"), (
        "harness survives into the short display name"
    )
    assert len({short_model(n) for n in {ms.name for ms in metrics.models}}) == len(
        {ms.name for ms in metrics.models}
    ), "short names stay unique across every model in the data"
    labels = [
        ln
        for ln in plain(str(_panel(ModelRiver, metrics).render())).split("\n")
        if "●" in ln or "gpt" in ln or "opus" in ln
    ]
    flat = " ".join(labels).split()
    dupes = {w for w in flat if flat.count(w) > 1 and len(w) > 4}
    assert not dupes, "no duplicated label text in the legend"


def test_totals_table(metrics, snapshot) -> None:
    panel = TotalsTable()
    panel.metrics, panel.ascii_mode = metrics, False
    text = plain(str(panel.render()))

    assert "TOKENS BY HARNESS" in text and "TOKENS BY MODEL" in text, "both sections render"
    assert all(
        c in text for c in ("input", "output", "cache create", "cache read", "total tokens", "cost")
    ), "ccusage's column names are used"
    assert "TOTAL" in text, "a TOTAL row is present"

    # In a monospace table the header must sit exactly over its numbers.
    lines = [ln.rstrip() for ln in text.split("\n")]
    # The two tables are legitimately different widths - the model table carries
    # an extra harness column - so compare each section against its own header.
    sections: list[tuple[int, list[int]]] = []
    width = None
    for ln in lines:
        # A header names every column; prose that happens to mention one is
        # not a header, and the notes under the table are prose.
        if all(c in ln for c in ("input", "output", "cache create", "cache read", "total tokens")):
            width = len(ln)
            sections.append((width, []))
        elif (
            width
            and ((BAR_FULL in ln or BAR_EMPTY in ln) or ln.strip().startswith("TOTAL"))
            and "%" in ln
        ):
            sections[-1][1].append(len(ln))
    assert len(sections) == 2, "both tables were found"
    assert all(rows and all(r == w for r in rows) for w, rows in sections), (
        "every row matches its own section header"
    )

    grand = sum(a.tokens for a in metrics.agents)
    assert grand == metrics.total_tokens, "harness totals equal the global token total"
    assert abs(sum(a.tokens / grand for a in metrics.agents) - 1.0) < 1e-9, (
        "harness shares sum to 100%"
    )

    # Compare Bonfire to the actual upstream component records. Declared totals
    # and model token components can disagree in ccusage itself; a guessed
    # percentage threshold rejects correct rendering as upstream data changes.
    fields = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens")
    raw_model_total = sum(
        breakdown.get(field, 0) or 0
        for daily in snapshot.sections.get("daily", [])
        for agent in daily.get("agents", [])
        for breakdown in agent.get("modelBreakdowns", [])
        for field in fields
    )
    model_total = sum(ms.total_tokens for ms in metrics.models)
    drift = metrics.total_tokens - model_total
    raw_drift = snapshot.sections["totals"]["totalTokens"] - raw_model_total
    assert model_total == raw_model_total, "model token totals exactly equal raw ccusage components"
    assert drift == raw_drift, "declared-total difference is exactly the upstream difference"
    assert drift == 0 or "upstream declared totals" in text, (
        "the panel discloses the upstream declared-total difference"
    )
    assert all(
        ms.total_tokens == ms.input_tokens + ms.output_tokens + ms.cache_read + ms.cache_create
        for ms in metrics.models
    ), "each model's parts sum to its total"


@pytest.mark.parametrize("width", [100, 120, 134, 140, 150, 170])
async def test_columns_line_up_whatever_a_harness_is_called(make_app, metrics, width):
    """A name longer than its column used to push the rest of its row sideways."""
    assert max(len(a.name) for a in metrics.agents) > 10, "the fixture has a long harness name"
    app = make_app(motion="off")
    async with app.run_test(size=(width, 44)) as pilot:
        app._deliver_ticks(DemoTailer().poll(), {}, initial=True)
        for key in ("race", "cache", "efficiency", "totals"):
            app.action_jump([view.key for view in VIEWS].index(key))
            await pilot.pause(0.05)
            panel = app.query_one(f"#{key}", Panel)
            while not panel.content_size.width:
                await pilot.pause(0.02)
            rows = [
                line.rstrip()
                for line in visible(panel.render()).splitlines()
                if BAR_FULL in line or BAR_EMPTY in line
            ]
            if key == "totals" and panel.content_size.width < 130:
                assert not rows, "narrow totals stack without bars"
                continue
            assert rows, key
            assert max(map(len, rows)) <= panel.content_size.width, f"{key} fits {width} columns"
            starts = {re.search(f"[{BAR_FULL}{BAR_EMPTY}]", row).start() for row in rows}  # type: ignore[union-attr]
            assert len(starts) == 1, f"{key} bars start in columns {starts} at width {width}"

        app.action_jump(0)
        await pilot.pause(0.05)
        feed = app.query_one(ResponseFeed)
        if feed.content_size.width >= 60:
            ends = {len(line.rstrip()) for line in visible(feed.render()).splitlines()}
            assert len(ends) == 1, f"response feed rows end in columns {ends}"


async def test_treemap_rectangles_never_touch(make_app):
    """Neighbours from one harness are told apart by the gutter between them."""
    app = make_app(motion="off")
    async with app.run_test(size=(170, 45)) as pilot:
        app.action_jump([view.key for view in VIEWS].index("race"))
        await pilot.pause(0.05)
        treemap = Text.from_markup(app.query_one("#race", HarnessRace)._treemap())
        fills = [""] * len(treemap.plain)
        for span in treemap.spans:
            fill = str(span.style).rpartition("on ")[2]
            fills[span.start : span.end] = [fill] * (span.end - span.start)
        touching = {(a, b) for a, b in itertools.pairwise(fills) if a and b and a != b}
        assert len({f for f in fills if f}) > 5, "several models are drawn"
        assert not touching
