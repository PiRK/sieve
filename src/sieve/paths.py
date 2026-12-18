"""Where the files are stored by default."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def default_data_dir() -> Path:
    """The directory for the application data of this user, as usual on each system."""
    if sys.platform == "win32":
        # Not APPDATA, because it may be copied over the network at each login and the
        # block filters are large.
        return _from_env("LOCALAPPDATA", "AppData/Local") / "Sieve"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Sieve"
    return _from_env("XDG_DATA_HOME", ".local/share") / "sieve"


def _from_env(name: str, default: str) -> Path:
    # The XDG specification says that relative paths must be ignored
    path = Path(os.environ.get(name, ""))
    return path if path.is_absolute() else Path.home() / default
