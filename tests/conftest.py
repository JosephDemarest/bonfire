"""Fixtures shared by the suite. No test reads real logs or starts ccusage."""

from __future__ import annotations

import copy
from collections.abc import Callable

import pytest
from helpers import OfflineBonfire

import bonfire.app
from bonfire.demo import demo_snapshot
from bonfire.metrics import Metrics, build_metrics
from bonfire.snapshot import Snapshot


@pytest.fixture(autouse=True)
def isolated_machine(request, tmp_path_factory, monkeypatch) -> None:
    """Give each test an empty home, its own state directory and no ccusage."""
    base = tmp_path_factory.mktemp("machine")
    for name in ("LOCALAPPDATA", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(base / "state"))
    if "live" in request.keywords:
        return
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(base / "home"))
    for name in (
        "BONFIRE_ARCHIVE",
        "BONFIRE_REMOTES",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "PI_AGENT_DIR",
        "ANTIGRAVITY_DATA_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    # Collectors started by a test must fail fast instead of downloading it.
    monkeypatch.setenv("BONFIRE_CCUSAGE", str(base / "no-such-ccusage"))


@pytest.fixture
def snapshot() -> Snapshot:
    return demo_snapshot()


@pytest.fixture
def metrics(snapshot) -> Metrics:
    return build_metrics(snapshot)


@pytest.fixture
def make_app(snapshot, monkeypatch) -> Callable[..., OfflineBonfire]:
    """Build an app that paints from a snapshot and never contacts a collector."""

    def make(data: Snapshot | None = None, **options) -> OfflineBonfire:
        cached = snapshot if data is None else data
        monkeypatch.setattr(bonfire.app, "load_cached", lambda: copy.deepcopy(cached))
        return OfflineBonfire(**options)

    return make
