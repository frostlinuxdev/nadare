# SPDX-License-Identifier: GPL-3.0-or-later
"""#2829: an update that only fits without the old files asks before it deletes them."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import contextmanager

import pytest
from PyQt6.QtWidgets import QMessageBox

from nadare import app, external_cli
from nadare.core.backends import REMOVE_OLD_FIRST
from nadare.core.config import Config
from nadare.gui.main_window import MainWindow
from nadare.gui.workers import BackendController, BackendWorker

FULL = (
    "Not enough disk space on /: need 70.0 GiB, 9.0 GiB free. The old and new files are both "
    f"there during the update. Free up space, or {REMOVE_OLD_FIRST}. Nothing was changed"
)


@pytest.fixture
def asked(tmp_path, qapp, monkeypatch):
    """A window, the jobs it started, and the boxes it showed; ``press`` picks the button."""
    monkeypatch.setattr(BackendController, "start", lambda *a, **k: True)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("nte", backend="direct-nte", title="NTE")
    window = MainWindow(config)
    window.jobs, window.boxes, window.press = [], [], "Cancel"
    monkeypatch.setattr(
        window.controller,
        "start",
        lambda profile, op, payload=None: window.jobs.append((op, payload)) or True,
    )

    def run(box):
        window.boxes.append(f"{box.text()} {box.informativeText()}")
        button = next((b for b in box.buttons() if b.text() == window.press), None)
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda _box: button)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", run)
    window.open_game("nte")
    window.jobs.clear()
    yield window
    window.close()
    window.deleteLater()
    qapp.processEvents()


def updates(window):
    return [payload for op, payload in window.jobs if op == "update"]


def test_agreeing_starts_the_update_that_removes_the_old_files(asked):
    asked.press = "Remove old files and update"
    asked._on_failed("nte", "update", FULL)
    assert len(asked.boxes) == 1
    text = asked.boxes[0]
    assert "need 70.0 GiB, 9.0 GiB free" in text
    assert "Your sign-in and saves stay" in text and "can't play until" in text
    assert updates(asked) == ["remove_old_files"]


def test_cancel_changes_nothing(asked):
    asked._on_failed("nte", "update", FULL)
    assert len(asked.boxes) == 1 and updates(asked) == []


def test_an_automatic_update_never_asks_or_deletes(asked, monkeypatch):
    asked.press = "Remove old files and update"
    monkeypatch.setattr(asked, "_auto_update_ended", lambda *a, **k: True)
    asked._on_failed("nte", "update", FULL)
    assert asked.boxes == [] and updates(asked) == []


@pytest.mark.parametrize("operation, message", [("update", "disk full"), ("repair", FULL)])
def test_other_failures_do_not_offer_it(asked, operation, message):
    asked.press = "Remove old files and update"
    asked._on_failed("nte", operation, message)
    assert updates(asked) == []


class _Backend:
    def __init__(self):
        self.said = []

    @contextmanager
    def removing_old_files(self):
        self.said.append("may remove")
        yield

    def update(self):
        self.said.append("update")


@pytest.mark.parametrize("payload, said", [
    (None, ["update"]), ("remove_old_files", ["may remove", "update"]),
])
def test_only_the_agreed_update_may_remove(monkeypatch, payload, said):
    worker = BackendWorker.__new__(BackendWorker)
    worker._operation, worker._payload = "update", payload
    monkeypatch.setattr(worker, "_run_operation", lambda backend: backend.update() or 0)
    backend = _Backend()
    worker._dispatch(backend)
    assert backend.said == said


def test_the_command_line_has_the_same_way_out():
    args = app.build_parser().parse_args(["update", "-p", "nte", "--remove-old-files"])
    assert args.remove_old_files is True
    assert app.build_parser().parse_args(["update", "-p", "nte"]).remove_old_files is False


@pytest.mark.parametrize("flags, said", [
    ([], ["update"]), (["--remove-old-files"], ["may remove", "update"]),
])
def test_the_command_only_removes_when_told_to(monkeypatch, flags, said):
    monkeypatch.setattr(external_cli, "warn_if_undone", lambda backend: None)
    backend = _Backend()
    args = app.build_parser().parse_args(["update", "-p", "nte", *flags])
    external_cli.update(backend, args, "nte")
    assert backend.said == said
