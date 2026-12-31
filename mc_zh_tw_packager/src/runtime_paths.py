"""Application paths shared by source and frozen executions."""

from __future__ import annotations

from pathlib import Path
import sys


def get_application_dir() -> Path:
    """Return the project directory in source mode or executable directory when frozen."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent
