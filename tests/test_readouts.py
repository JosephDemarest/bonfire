"""Regression tests for the aggregate readouts: today's figure, the efficiency
spread and the live-burn countdown."""

import re
import unittest
from datetime import date, datetime, timedelta

from bonfire.metrics import Block, Metrics, ModelStat, build_metrics, day_window
from bonfire.panels import EfficiencyBoard, LiveBurn
from bonfire.snapshot import Snapshot


def _day(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


class TodayTests(unittest.TestCase):
    def test_today_is_the_calendar_day_not_the_last_active_one(self):
        # ccusage emits rows only for days with usage: nothing yet today.
        snap = Snapshot(
            sections={
                "daily": [
                    {"period": _day(-3), "totalCost": 4.0, "agents": []},
                    {"period": _day(-1), "totalCost": 7.0, "agents": []},
                ],
                "totals": {},
            }
        )
        m = build_metrics(snap)
        self.assertEqual(m.today_cost, 0.0)
        self.assertEqual(m.yesterday_cost, 7.0)
        series = day_window(m.days, m.by_day)
        self.assertEqual(series[-1], 0.0)
        self.assertEqual(series[-2], 7.0)

    def test_a_row_dated_ahead_of_the_clock_is_kept(self):
        snap = Snapshot(
            sections={
                "daily": [
                    {"period": _day(0), "totalCost": 2.0, "agents": []},
                    {"period": _day(1), "totalCost": 3.0, "agents": []},
                ],
                "totals": {},
            }
        )
        m = build_metrics(snap)
        self.assertEqual((m.today_cost, m.yesterday_cost), (3.0, 2.0))


class EfficiencyTests(unittest.TestCase):
    def _render(self, models, unpriced=()):
        board = EfficiencyBoard()
        board.metrics = Metrics(models=models, unpriced_models=list(unpriced))
        return board.render_panel()

    def test_spread_ignores_free_and_unpriced_models(self):
        text = self._render(
            [
                ModelStat("opus", "claude", cost=75.0, output_tokens=1_000_000),
                ModelStat("sonnet", "claude", cost=15.0, output_tokens=1_000_000),
                ModelStat("openrouter/free", "pi", cost=0.0, output_tokens=1_000_000),
                ModelStat("mystery", "pi", cost=0.0, output_tokens=1_000_000),
            ],
            unpriced=["mystery"],
        )
        self.assertIn("5x", text)
        self.assertIn("between opus (claude) and sonnet (claude)", text)

    def test_spread_needs_two_priced_models(self):
        text = self._render(
            [
                ModelStat("opus", "claude", cost=75.0, output_tokens=1_000_000),
                ModelStat("openrouter/free", "pi", cost=0.0, output_tokens=1_000_000),
            ]
        )
        self.assertIn("spread needs two priced models", text)
        self.assertNotIn("75x", text)


class LiveBurnTests(unittest.TestCase):
    def test_countdown_runs_from_the_clock_not_the_fetch(self):
        now = datetime.now().astimezone()
        block = Block(
            start=now - timedelta(hours=2),
            end=now + timedelta(hours=3),
            actual_end=now - timedelta(minutes=90),
            is_active=True,
            remaining_min=999,
        )  # frozen at fetch time
        panel = LiveBurn()
        panel.metrics = Metrics(blocks=[block], active_block=block)
        text = panel.render_panel()
        found = re.search(r"(\d+)m\[/\] \[[^]]*\]left of", text)
        assert found is not None
        left = int(found.group(1))
        self.assertIn(left, (179, 180))
        self.assertNotIn("999", text)
