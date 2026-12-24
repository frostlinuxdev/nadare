# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Saving the logs as a zip leaves the window alive.

Hiding private data in many large logs takes seconds to a minute. That ran in the window's own
thread, so the desktop offered to close Nadare.
"""

from __future__ import annotations

import threading
import time

import pytest
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QFileDialog, QMessageBox

from nadare.core import logview


@pytest.fixture(params=["logs", "report"])
def save(request, qapp, tmp_path, monkeypatch):
    target = tmp_path / "out.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    if request.param == "logs":
        from nadare.gui.logs_dialog import LogsDialog

        dialog = LogsDialog([], directory=tmp_path, follow=False)
        yield dialog._save_zip
    else:
        from nadare.gui.support_report import ReportDialog

        dialog = ReportDialog(None, "", logs_dir=tmp_path)
        yield dialog._save_bundle
    dialog.deleteLater()


def test_the_window_stays_alive_while_the_zip_is_written(save, monkeypatch):
    threads: list[threading.Thread] = []
    ticks: list[float] = []

    def slow(*_args, **_options):
        threads.append(threading.current_thread())
        time.sleep(1.0)
        return 1

    monkeypatch.setattr(logview, "diagnostic_bundle", slow)
    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    save()
    timer.stop()
    assert threads and threads[0] is not threading.main_thread()
    assert len(ticks) >= 10


def test_a_failure_is_still_shown(save, monkeypatch):
    def fail(*_args, **_options):
        raise OSError("disk full")

    monkeypatch.setattr(logview, "diagnostic_bundle", fail)
    told: list[str] = []
    for kind in ("critical", "warning"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a: told.append(a[-1]))
    save()
    assert len(told) == 1 and "disk full" in told[0]
