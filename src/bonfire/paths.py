"""Where Bonfire keeps its cache, preferences and collector discovery file."""

from __future__ import annotations

import os
from pathlib import Path


def state_dir() -> Path:
    r"""The per-user state directory, created on first use.

    ``%LOCALAPPDATA%\bonfire`` on Windows, ``$XDG_CACHE_HOME/bonfire`` or
    ``~/.cache/bonfire`` elsewhere.
    """
    root = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    directory = (Path(root) if root else Path.home() / ".cache") / "bonfire"
    directory.mkdir(parents=True, exist_ok=True)
    return directory
