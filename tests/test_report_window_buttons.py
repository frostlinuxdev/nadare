# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The report window hands nothing out before the report is there."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtWidgets import QApplication
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.gui.support_report import ReportDialog
from nadare.gui.system_check import SystemCheckDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_copy_and_save_wait_for_the_report(qapp):
    dialog = ReportDialog(None, "demo")
    buttons = (dialog.copy_button, dialog.save_button, dialog.bundle_button)
    try:
        assert not any(button.isEnabled() for button in buttons)
        dialog.set_report("the report")
        assert all(button.isEnabled() for button in buttons)
    finally:
        dialog.deleteLater()


def test_copy_waits_for_the_system_check(qapp, monkeypatch):
    dialog = SystemCheckDialog(None, {"profiles": {}})
    monkeypatch.setattr(
        "nadare.gui.system_check.QThreadPool.globalInstance",
        lambda: type("Pool", (), {"start": lambda self, task: None})(),
    )
    try:
        dialog.run_check()
        assert not dialog.copy_button.isEnabled()
        dialog._show_result("GPU: ok")
        assert dialog.copy_button.isEnabled()
        dialog.run_check()  # again: the old answer is gone
        assert not dialog.copy_button.isEnabled()
    finally:
        dialog.deleteLater()
