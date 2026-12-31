"""Command line options and the saved motion preference."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

import pytest

import bonfire.cli
from bonfire.app import Bonfire
from bonfire.demo import DemoClient, demo_snapshot
from bonfire.formatting import money
from bonfire.metrics import build_metrics
from bonfire.paths import state_dir
from bonfire.preferences import MOTION_MODES, load_motion, save_motion
from bonfire.snapshot import save_cached


def test_motion_preference_round_trips_and_survives_bad_files():
    path = state_dir() / "preferences.json"
    assert load_motion() == "lively", "missing preference defaults to Lively"
    for mode in MOTION_MODES:
        assert save_motion(mode)
        assert load_motion() == mode
    path.write_text("not json", encoding="utf-8")
    assert load_motion() == "lively"
    path.write_text(json.dumps({"motion": "not-a-mode"}), encoding="utf-8")
    assert load_motion() == "lively"
    with pytest.raises(ValueError):
        save_motion("not-a-mode")


def test_command_line_motion_overrides_the_saved_one():
    save_motion("spectacle")
    assert Bonfire().motion_mode == "spectacle"
    assert Bonfire(motion="off").motion_mode == "off"


def test_options_reach_the_app():
    with patch.object(bonfire.cli, "Bonfire") as app:
        assert bonfire.cli.main(["--motion", "off", "--ascii"]) == 0
    assert app.call_args.kwargs == {
        "ascii_mode": True,
        "motion": "off",
        "view": "overview",
        "harness": None,
    }
    app.return_value.run.assert_called_once_with()


def test_demo_replaces_the_collector_and_is_labelled():
    with patch.object(bonfire.cli, "Bonfire") as app:
        assert bonfire.cli.main(["--demo", "--view", "totals"]) == 0
    assert isinstance(app.call_args.kwargs["client"], DemoClient)
    assert app.call_args.kwargs["banner"] == "DEMO DATA"
    assert app.call_args.kwargs["view"] == "totals"


@pytest.mark.parametrize("option", ["--snapshot", "--diagnostics"])
def test_demo_never_reaches_real_usage(option, snapshot, capsys):
    save_cached(snapshot)
    real = AssertionError("the demo must not touch real usage")
    with (
        patch.object(bonfire.cli, "CollectorClient", side_effect=real),
        patch.object(bonfire.cli, "load_cached", side_effect=real),
    ):
        assert bonfire.cli.main(["--demo", option]) == 0
    out = capsys.readouterr().out
    if option == "--snapshot":
        assert out.startswith("DEMO DATA\n")
        assert money(build_metrics(demo_snapshot()).total_cost) in out
    else:
        assert json.loads(out)


@pytest.mark.parametrize("argv", [["--motion", "unknown"], ["--view", "unknown"]])
def test_invalid_choices_are_rejected(argv, capsys):
    with pytest.raises(SystemExit) as error:
        bonfire.cli.main(argv)
    assert error.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_snapshot_prints_a_fresh_cache_without_a_collector(snapshot, capsys):
    snapshot.hosts = {
        "devbox": {"at": time.time(), "mirror_at": time.time()},
        "laptop": {"error": "TimeoutError: asleep"},
    }
    save_cached(snapshot)
    unused = AssertionError("a fresh cache needs no collector")
    with patch.object(bonfire.cli, "CollectorClient", side_effect=unused):
        assert bonfire.cli.main(["--snapshot"]) == 0
    out = capsys.readouterr().out
    assert money(build_metrics(snapshot).total_cost) in out
    assert "devbox included" in out
    assert "laptop not included - TimeoutError: asleep" in out
