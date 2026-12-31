"""Ensure an engine upgrade cannot display cached costs from older pricing."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bonfire import ccusage, snapshot


class CacheVersionTests(unittest.TestCase):
    def test_engine_upgrade_invalidates_fresh_cache(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(snapshot, "state_dir", return_value=Path(tmp)),
        ):
            snap = snapshot.Snapshot(
                sections={"totals": {"totalCost": 1_234.56}}, fetched_at=time.time()
            )
            snapshot.save_cached(snap)
            self.assertEqual(snapshot.load_cached().sections, snap.sections)
            self.assertFalse(snapshot.load_cached().is_stale)
            with patch.object(snapshot, "CCUSAGE_PIN", "future-version"):
                self.assertTrue(snapshot.load_cached().empty)

    def test_legacy_cache_without_engine_version_is_rejected(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(snapshot, "state_dir", return_value=Path(tmp)),
        ):
            Path(tmp, "snapshot.json").write_text(
                json.dumps(
                    {
                        "version": snapshot.SNAPSHOT_VERSION,
                        "sections": {"totals": {"totalCost": 1_234.56}},
                        "fetched_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(snapshot.load_cached().empty)

    def test_subpass_does_not_read_live_antigravity(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(ccusage, "state_dir", return_value=Path(tmp)),
            patch.dict(os.environ, {"ANTIGRAVITY_DATA_DIR": "live-databases"}),
        ):
            env = ccusage.sub_env(Path(tmp, "pi"))
            self.assertEqual(env["ANTIGRAVITY_DATA_DIR"], str(Path(tmp, "empty")))
            self.assertEqual(os.environ["ANTIGRAVITY_DATA_DIR"], "live-databases")
            self.assertEqual(ccusage.ccusage_env()["ANTIGRAVITY_DATA_DIR"], "live-databases")
