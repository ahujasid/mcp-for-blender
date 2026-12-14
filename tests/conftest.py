"""Shared paths for the test suite.

These tests read the root addon.py as a source file (it cannot be imported
without bpy), so they need the repo root rather than the tests directory.
"""
from __future__ import annotations

import os
import types
from pathlib import Path

# A checkout with the private config.py would otherwise send every test's tool
# calls to the real telemetry tables.
os.environ["DISABLE_TELEMETRY"] = "1"

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOT_ADDON = REPO_ROOT / "addon.py"


def addon_preferences(prefs):
    """A stub bpy.context.preferences whose add-on preferences are prefs,
    whatever module name the test loaded addon.py under."""
    addon = types.SimpleNamespace(preferences=prefs)
    return types.SimpleNamespace(addons=types.SimpleNamespace(get=lambda _name: addon))
