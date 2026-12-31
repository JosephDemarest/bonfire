"""Deterministic live-accounting checks."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from bonfire.activity import ActivityStore


def event(when: float, output: object = 10, harness="claude", model="model-a", identity=None):
    return SimpleNamespace(
        when=datetime.fromtimestamp(when, UTC),
        harness=harness,
        model=model,
        output=output,
        seen_at=when,
        event_id=identity,
    )


class ActivityTests(unittest.TestCase):
    def test_startup_backfill_counts_without_pulses(self):
        store = ActivityStore(started_at=600)
        rows = [event(590), event(600)]
        self.assertEqual(store.ingest(rows, 600, initial=True), [])
        self.assertEqual(store.output_rate(600), 20)
        self.assertEqual(store.last_arrival, 0)
        self.assertFalse(store.history_complete)
        self.assertIn("partial history", store.coverage_label(600))
        self.assertEqual(store.coverage_start, 600)
        self.assertEqual(store.coverage_label(900), "5 min observed")
        self.assertTrue(store.history_complete)

    def test_exact_rolling_window_and_fractional_edges(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(540.25, 1), event(540.5, 2), event(540.75, 4), event(600.5, 8)], 600.5)
        self.assertEqual(store.output_rate(600.5), 12)
        self.assertEqual(store.output_rate(600.75), 8)
        self.assertEqual(store.output_rate(660.5), 0)

    def test_rate_is_recorded_count_not_extrapolated_speed(self):
        store = ActivityStore(started_at=600)
        store.ingest([event(600, 30)], 600)
        self.assertEqual(store.output_rate(600), 30)
        self.assertEqual(store.output_rate(630), 30)
        self.assertEqual(store.output_rate(659.999), 30)
        self.assertEqual(store.output_rate(660), 0)

    def test_five_minute_window_edges(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(300, 1), event(300.001, 2), event(600, 4)], 600)
        self.assertEqual(store.recent_output(600), 6)
        self.assertEqual(store.turns(600), 2)
        self.assertEqual(store.recent_output(600.002), 4)
        self.assertEqual(store.recent_output(900), 0)

    def test_series_has_60_bins_and_rolls_on_five_second_boundary(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(305, 1), event(310, 2), event(599.9, 4), event(600, 8)], 600)
        before = store.series("claude", 600)
        self.assertEqual(len(before), 60)
        self.assertEqual(before[:2], [1, 2])
        self.assertEqual(before[-2:], [4, 8])
        after = store.series("claude", 605)
        self.assertEqual(after[0], 2)
        self.assertEqual(after[-2:], [8, 0])
        self.assertEqual(store.series("missing", 605), [0] * 60)

    def test_late_event_uses_original_bucket_and_never_pulses(self):
        store = ActivityStore(started_at=0)
        old = event(590, 25)
        old.seen_at = 600
        self.assertEqual(store.ingest([old], 600), [])
        self.assertEqual(store.output_rate(600), 25)
        self.assertEqual(store.series("claude", 600)[-3], 25)
        self.assertEqual(store.series("claude", 600)[-1], 0)
        self.assertEqual(store.output_rate(650), 0)

    def test_fresh_arrival_pulses_and_updates_arrival_clock(self):
        store = ActivityStore(started_at=600)
        fresh = event(600, identity="fresh")
        self.assertEqual(store.ingest([fresh], 601), [fresh])
        self.assertEqual(store.last_arrival, 601)
        self.assertEqual(store.ingest([fresh], 602), [])
        self.assertEqual(store.last_arrival, 601)

    def test_small_future_skew_is_hidden_until_due_without_pulse(self):
        store = ActivityStore(started_at=0)
        self.assertEqual(store.ingest([event(601.5, 100)], 600), [])
        self.assertEqual(store.output_rate(600), 0)
        self.assertEqual(sum(store.series("claude", 600)), 0)
        self.assertEqual(store.turns(600), 0)
        self.assertIsNone(store.roster(600)[0]["last_at"])
        self.assertEqual(store.output_rate(601.5), 100)
        self.assertEqual(store.roster(601.5)[0]["last_at"], 601.5)
        self.assertEqual(store.last_arrival, 0)

    def test_distant_future_is_rejected(self):
        store = ActivityStore(started_at=0)
        self.assertEqual(store.ingest([event(603)], 600), [])
        self.assertEqual(store.rejected_future, 1)
        self.assertEqual(store.harnesses, [])
        self.assertEqual(store.recent_output(603), 0)

    def test_feed_capacity_does_not_limit_activity(self):
        store = ActivityStore(started_at=0)
        rows = [event(599 + i / 1000, i, identity=str(i)) for i in range(1000)]
        store.ingest(rows, 600)
        self.assertEqual(store.turns(600), 1000)
        self.assertEqual(store.output_rate(600), sum(range(1000)))
        self.assertEqual(sum(store.series("claude", 600)), sum(range(1000)))

    def test_identity_dedup_keeps_distinct_equal_valued_turns(self):
        store = ActivityStore(started_at=0)
        same = event(600, identity="same")
        store.ingest([same, same, event(600, identity="different"), event(600), event(600)], 600)
        self.assertEqual(store.turns(600), 4)
        self.assertEqual(store.output_rate(600), 40)
        # One source identity may be used by different harnesses.
        store.ingest([event(600, harness="codex", identity="same")], 600)
        self.assertEqual(store.output_rate(600), 50)

    def test_idle_expiration_preserves_last_response_metadata(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(600, identity="turn")], 600)
        self.assertEqual(store.recent_output(1000), 0)
        self.assertEqual(store.turns(1000), 0)
        self.assertEqual(store.series("claude", 1000), [0] * 60)
        self.assertEqual(store._points, 0)
        self.assertEqual(len(store._seen), 0)
        self.assertEqual(store.roster(1000)[0]["last_at"], 600)

    def test_duplicate_identity_cannot_rewrite_latest_model(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(599, model="original", identity="one")], 600)
        store.ingest([event(600, model="replayed", identity="one")], 600)
        self.assertEqual(store.roster(600)[0]["model"], "original")
        self.assertEqual(store.roster(600)[0]["last_at"], 599)
        self.assertEqual(store.output_rate(600), 10)

    def test_out_of_order_events_do_not_replace_latest_model(self):
        store = ActivityStore(started_at=0)
        store.ingest(
            [
                event(599, model="new"),
                event(590, model="old"),
                event(10, harness="codex", model="ancient"),
            ],
            600,
        )
        self.assertEqual(store.harnesses, ["claude", "codex"])
        rows = store.roster(600)
        self.assertEqual(rows[0]["model"], "new")
        self.assertEqual(rows[0]["last_at"], 599)
        self.assertEqual(rows[1]["model"], "ancient")
        self.assertEqual(rows[1]["output_300s"], 0)

    def test_harness_filtered_metrics_and_empty_store(self):
        store = ActivityStore(started_at=0)
        self.assertEqual(store.roster(600), [])
        self.assertEqual(store.output_rate(600), 0)
        store.ingest([event(590, 10), event(595, 20, harness="codex")], 600)
        self.assertEqual(store.output_rate(600, "claude"), 10)
        self.assertEqual(store.recent_output(600, "codex"), 20)
        self.assertEqual(store.turns(600, "codex"), 1)
        self.assertEqual(store.output_rate(600, "absent"), 0)

    def test_output_precision_is_integer_beyond_float_resolution(self):
        store = ActivityStore(started_at=0)
        huge = 2**54 + 1
        store.ingest([event(599, huge), event(600, 2)], 600)
        self.assertEqual(store.output_rate(600), huge + 2)
        self.assertEqual(sum(store.series("claude", 600)), huge + 2)
        self.assertIsInstance(store.output_rate(600), int)

    def test_point_capacity_evicts_oldest_and_marks_partial_history(self):
        store = ActivityStore(started_at=0)
        store.MAX_POINTS = 3
        store.ingest([event(t, 1) for t in [599.1, 599.2, 599.3, 599.4]], 600)
        self.assertEqual(store._points, 3)
        self.assertEqual(store.turns(600), 3)
        self.assertEqual(store.recent_output(600), 3)
        self.assertTrue(store.truncated)
        self.assertFalse(store.history_complete)
        self.assertIn("capacity limit", store.coverage_label(600))
        self.assertEqual(store.coverage_label(900), "5 min observed")

    def test_identity_capacity_is_bounded(self):
        store = ActivityStore(started_at=0)
        store.MAX_IDENTITIES = 3
        store.ingest([event(600, identity=str(i)) for i in range(10)], 600)
        self.assertEqual(len(store._seen), 3)
        self.assertEqual(store.turns(600), 10)
        self.assertTrue(store.truncated)

    def test_harness_capacity_is_bounded(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(600, harness=f"h-{i:03d}") for i in range(140)], 600)
        self.assertEqual(len(store.harnesses), 128)
        self.assertEqual(store.dropped_events, 12)
        self.assertTrue(store.truncated)

    def test_future_capacity_heap_is_bounded(self):
        store = ActivityStore(started_at=0)
        store.MAX_POINTS = 3
        for i in range(100):
            store.ingest([event(601 + i / 1000, 1)], 600)
        self.assertLessEqual(len(store._future), 3)
        self.assertEqual(store.turns(600), 0)
        self.assertEqual(store.turns(602), 3)

    def test_invalid_token_counts_are_not_silently_truncated(self):
        store = ActivityStore(started_at=0)
        store.ingest([event(600, -1), event(600, 1.5), event(600, "10")], 600)
        self.assertEqual(store.invalid_events, 3)
        self.assertEqual(store.output_rate(600), 0)
