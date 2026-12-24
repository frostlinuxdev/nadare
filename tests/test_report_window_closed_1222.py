# SPDX-License-Identifier: GPL-3.0-or-later
"""The support report window goes away when it is closed, also while its report is being made."""

from __future__ import annotations

import threading

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool
from PyQt6.QtWidgets import QApplication

from nadare.core.config import Config
from nadare.gui import support_report
from nadare.gui.main_window import MainWindow


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", backend="direct-pgr", title="A")
    config.save()
    window = MainWindow(config)
    yield window
    window.controller._workers.clear()
    window.close()
    window.deleteLater()
    app.processEvents()


def _settle():
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


@pytest.mark.parametrize("close", ["close", "reject"])
def test_a_closed_report_window_is_deleted_and_a_late_report_is_dropped(
    window, monkeypatch, close
):
    ready, errors = threading.Event(), []
    monkeypatch.setattr("sys.excepthook", lambda *exc: errors.append(exc))
    real_run = support_report.ReportTask.run

    def slow(task):
        ready.wait(10)
        real_run(task)

    monkeypatch.setattr(support_report.ReportTask, "run", slow)
    for _ in range(3):
        window._show_support_report("a")
        getattr(window._report_dialog, close)()
        _settle()
    ready.set()
    QThreadPool.globalInstance().waitForDone(10000)
    _settle()
    assert window.findChildren(support_report.ReportDialog) == []
    assert errors == []
