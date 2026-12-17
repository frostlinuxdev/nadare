# SPDX-License-Identifier: GPL-3.0-or-later
"""MainWindow start-up timers go through ``_startup_timer``, which conftest disables.

A raw ``QTimer.singleShot`` added to ``MainWindow.__init__`` leaves a timer from one test
that fires inside a later test and can open a message box from a background thread. One
entry point keeps every start-up check neutral in unit tests.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtCore import QTimer
except Exception:  # noqa: BLE001 - PyQt6 may be missing
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.gui.main_window import MainWindow

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "src" / "nadare" / "gui" / "main_window.py"


def _raw_startup_single_shots(source: str) -> list[int]:
    tree = ast.parse(source)
    found: list[int] = []
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == "MainWindow"):
            continue
        for item in node.body:
            if not (isinstance(item, ast.FunctionDef) and item.name == "__init__"):
                continue
            for call in ast.walk(item):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "singleShot"
                ):
                    continue
                value = call.func.value
                if isinstance(value, ast.Name) and value.id == "QTimer":
                    found.append(call.lineno)
    return found


def test_main_window_schedules_startup_checks_through_the_stubbed_entry():
    found = _raw_startup_single_shots(MAIN.read_text(encoding="utf-8"))
    assert not found, (
        "Start-up checks on MainWindow must call self._startup_timer(delay, callback) so "
        f"conftest neutralizes them; raw QTimer.singleShot at lines {found}"
    )


def test_the_scan_catches_a_new_raw_startup_timer():
    old = (
        "class MainWindow:\n"
        "    def __init__(self):\n"
        "        QTimer.singleShot(3000, self._new_check)\n"
    )
    assert _raw_startup_single_shots(old) == [3]
    new = (
        "class MainWindow:\n"
        "    def __init__(self):\n"
        "        self._startup_timer(3000, self._new_check)\n"
    )
    assert _raw_startup_single_shots(new) == []


def test_conftest_neutralizes_the_startup_timer(monkeypatch):
    scheduled: list[object] = []
    monkeypatch.setattr(
        QTimer, "singleShot", staticmethod(lambda delay, callback: scheduled.append(callback))
    )
    MainWindow._startup_timer(object(), 10, lambda: None)
    assert scheduled == [], "conftest must neutralize MainWindow._startup_timer in unit tests"
