"""Pytest bootstrap: make the src/ layout importable without PYTHONPATH.

The project is a pure-stdlib src-layout package; the documented unittest
command uses ``PYTHONPATH=src``.  This conftest keeps ``pytest`` invocations
from the repository root working as well (pytest loads the root conftest and
imports it early, before collecting test modules).
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
