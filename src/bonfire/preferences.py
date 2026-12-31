"""The one saved preference: the motion mode."""

from __future__ import annotations

import json
from pathlib import Path

from bonfire.paths import state_dir

MOTION_MODES = ("lively", "spectacle", "off")


def _preferences_path() -> Path:
    return state_dir() / "preferences.json"


def load_motion() -> str:
    try:
        mode = json.loads(_preferences_path().read_text(encoding="utf-8")).get("motion")
        return mode if mode in MOTION_MODES else "lively"
    except (OSError, ValueError, AttributeError):
        return "lively"


def save_motion(mode: str) -> bool:
    if mode not in MOTION_MODES:
        raise ValueError("Unknown motion mode")
    try:
        path = _preferences_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"motion": mode}), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False
