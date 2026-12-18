"""Graphical interface, made with Qt."""

from __future__ import annotations

import sys


def main() -> None:
    try:
        from .app import run
    except ModuleNotFoundError as e:
        if (e.name or "").partition(".")[0] not in ("PySide6", "qrcode"):
            raise
        sys.exit(f"{e.name} is missing. Install it with: pip install sieve-wallet[gui]")
    sys.exit(run(sys.argv))
