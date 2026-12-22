# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A stopped or offline-paused download hands its slot and its lock over cleanly."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt

from nadare.core import process
from nadare.core.backends import BackendError
from nadare.core.config import Config
from nadare.core.events import Cancelled
from nadare.gui import workers as workers_module
from nadare.gui.workers import BackendWorker
from tests.test_offline_pause_1949 import FakeClock, FakeProbe, _make_controller, qapp  # noqa: F401


@pytest.mark.parametrize("operation", ["remake_prefix", "launch"])
def test_the_line_moves_on_when_an_offline_paused_game_does_something_else(
    tmp_path, qapp, monkeypatch, operation  # noqa: F811
):
    clock = FakeClock(0.0)
    controller, workers = _make_controller(
        tmp_path, monkeypatch, probe=FakeProbe([False] * 3), clock=clock
    )
    try:
        assert controller.start("a", "update")
        controller.set_download_host("a", "cdn.example.com", 443)
        assert controller.start("b", "install") and controller.is_waiting("b")
        for _ in range(3):
            clock.advance(5.0)
            controller.poll_connection()
        assert controller.is_offline_paused("a")

        assert controller.start("a", operation)  # takes the place of the paused update
        assert controller.is_waiting("b")  # still offline: nothing to start yet
        clock.advance(5.0)
        controller.poll_connection()  # the connection is back

        assert controller.running_operation("a") == operation
        assert controller.running_operation("b") == "install"
    finally:
        controller._workers.clear()
        controller.shutdown(wait_ms=100)


@pytest.mark.parametrize(
    "error, signal",
    [(Cancelled(), "cancelled"), (BackendError("no"), "failed"), (ValueError("odd"), "failed")],
)
def test_a_stopped_operation_has_let_go_of_its_lock_when_it_says_so(
    tmp_path, qapp, monkeypatch, error, signal  # noqa: F811
):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("a", backend="direct-pgr", title="A")
    held = []

    def refuse(*_args, **_kwargs):
        held.append(process.operation_in_progress("a"))
        raise error

    monkeypatch.setattr(workers_module, "create", refuse)
    worker = BackendWorker(config, "a", "update")
    told = []
    getattr(worker, signal).connect(
        lambda *_a: told.append(process.operation_in_progress("a")),
        Qt.ConnectionType.DirectConnection,
    )
    worker.run()

    assert held == [True]  # the operation itself ran under the lock
    assert told == [False]  # and a resume started from the signal can take it
