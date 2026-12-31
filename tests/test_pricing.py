"""Bonfire's dated ccusage price overrides and cache invalidation."""

import json
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from bonfire import ccusage, snapshot


class PricingTests(unittest.TestCase):
    def test_official_model_rates_and_free_routers(self):
        config = json.loads(ccusage.PRICING_CONFIG.read_text(encoding="utf-8"))
        actual = config["defaults"]["pricingOverrides"]
        # USD per million: Anthropic and OpenAI pricing pages; Kilo/OpenRouter
        # router pages. ccusage 20.0.26 prices Opus 5.5 and GPT-6 Sol/Luna
        # itself, with tiers. Haiku 5.5 carries its <=100k-prompt rates only.
        expected = {
            "claude-sonnet-5-5": ("2", "10", "2.50", "0.10"),
            "claude-haiku-5-5": ("0.10", "0.50", "0.125", "0.01"),
            "gpt-6.1-sol": ("2", "10", "2.50", "0.10"),
            "kilo-auto/free": ("0", "0", "0", "0"),
            "openrouter/free": ("0", "0", "0", "0"),
        }
        self.assertEqual(set(actual), set(expected))
        fields = (
            "inputCostPerToken",
            "outputCostPerToken",
            "cacheCreationInputTokenCost",
            "cacheReadInputTokenCost",
        )
        million = Decimal(1_000_000)
        for model, rates in expected.items():
            with self.subTest(model=model):
                self.assertEqual(set(actual[model]), set(fields))
                self.assertEqual(
                    tuple(Decimal(str(actual[model][key])) * million for key in fields),
                    tuple(map(Decimal, rates)),
                )

    def test_costs_are_calculated_not_read_from_harness_logs(self):
        # omp logs gpt-5.6-sol at GPT-5.5 rates; auto mode would pass that on.
        config = json.loads(ccusage.PRICING_CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(config["defaults"]["mode"], "calculate")

    def test_harness_priced_models_are_not_called_unpriced(self):
        def mb(name, cost, missing=True):
            return {"modelName": name, "cost": cost, "missingPricing": missing}

        sections = {
            "daily": [
                {
                    "period": "2026-09-01",
                    "agents": [
                        {
                            "agent": "omp",
                            "modelBreakdowns": [
                                mb("[omp] ~anthropic/claude-sonnet-latest", 2.50),
                                mb("[omp] gpt-5.6-sol", 40.00, missing=False),
                            ],
                        },
                        {
                            "agent": "antigravity",
                            "modelBreakdowns": [mb("model_placeholder_m301", 0.0)],
                        },
                    ],
                },
                {
                    "period": "2026-09-02",
                    "agents": [
                        {
                            "agent": "omp",
                            "modelBreakdowns": [mb("[omp] ~anthropic/claude-sonnet-latest", 0.0)],
                        }
                    ],
                },
            ],
            "totals": {
                "unpricedModels": ["[pi] ~anthropic/claude-sonnet-latest", "model_placeholder_m301"]
            },
        }
        snapshot.classify_unpriced(sections)
        self.assertEqual(sections["totals"]["unpricedModels"], ["model_placeholder_m301"])
        self.assertEqual(
            sections["totals"]["harnessPricedModels"], ["[omp] ~anthropic/claude-sonnet-latest"]
        )

    def test_all_ccusage_calls_receive_pricing_config(self):
        finished = MagicMock(returncode=0)
        finished.communicate.return_value = ('{"totals": {}}', "")
        with (
            patch.object(ccusage, "resolve_ccusage", return_value=["ccusage"]),
            patch.object(ccusage.subprocess, "Popen", return_value=finished) as run,
        ):
            self.assertEqual(ccusage.run_ccusage(["daily"]), {"totals": {}})
        argv = run.call_args.args[0]
        self.assertEqual(
            argv[-4:], ["--json", "--offline", "--config", str(ccusage.PRICING_CONFIG)]
        )

    def test_a_failed_pass_says_why(self):
        failed = MagicMock(returncode=1)
        failed.communicate.return_value = ("", "resolving\nerror: registry unreachable\n")
        with (
            patch.object(ccusage, "resolve_ccusage", return_value=["ccusage"]),
            patch.object(ccusage.subprocess, "Popen", return_value=failed),
            self.assertRaisesRegex(RuntimeError, "exited 1: error: registry unreachable$"),
        ):
            ccusage.run_ccusage(["daily"])

    def test_old_pricing_snapshot_is_discarded(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(snapshot, "state_dir", return_value=Path(temp)),
        ):
            (Path(temp) / "snapshot.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "ccusage_version": ccusage.CCUSAGE_PIN,
                        "sections": {"totals": {"totalCost": 1000}},
                        "blocks": {},
                        "fetched_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(snapshot.load_cached().empty)
