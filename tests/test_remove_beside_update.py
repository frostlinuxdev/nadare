# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""Remove and other work on the same game do not cross in the window.

The question stays open as long as the player likes, and an automatic update can start behind
it. A removal has no worker of its own in the controller, so nothing there held a new job back.
"""

from __future__ import annotations

import pytest
from _gui_smoke_helpers import (  # noqa: F401 - helpers and pytest fixtures, found by name
    _collect_garbage_between_tests,
    _empty_config,
    qapp,
)
from PyQt6.QtWidgets import QMessageBox

from nadare.core.backends import Status
from nadare.gui.main_window import MainWindow


@pytest.fixture
def window(tmp_path, qapp, monkeypatch):
    config = _empty_config(tmp_path)
    config.add_profile("g", backend="direct-wuwa", title="G")
    config.profiles["g"]["auto_update"] = True
    config.save()
    win = MainWindow(config)
    said: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda _p, _t, text, *a, **k: said.append(text))
    )
    win.said = said
    yield win
    win._busy.clear()
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _answer_yes(monkeypatch, meanwhile):
    def answer(_box):
        meanwhile()
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "exec", answer)


def test_an_update_started_behind_the_question_is_not_crossed(window, monkeypatch):
    removed: list[str] = []
    monkeypatch.setattr(window, "_remove_game", lambda name, *a, **k: removed.append(name))
    _answer_yes(monkeypatch, lambda: window._busy.update(g="update"))
    window._on_remove_requested("g")
    assert removed == []
    assert window._busy["g"] == "update"
    assert any("busy" in text for text in window.said)


def test_a_game_removed_elsewhere_behind_the_question_is_left(window, monkeypatch):
    removed: list[str] = []
    monkeypatch.setattr(window, "_remove_game", lambda name, *a, **k: removed.append(name))
    _answer_yes(monkeypatch, lambda: window.config.profiles.pop("g"))
    window._on_remove_requested("g")
    assert removed == []


def test_an_undisturbed_yes_still_removes(window, monkeypatch):
    removed: list[str] = []
    monkeypatch.setattr(window, "_remove_game", lambda name, *a, **k: removed.append(name))
    _answer_yes(monkeypatch, lambda: None)
    window._on_remove_requested("g")
    assert removed == ["g"]


@pytest.mark.parametrize("operation", ["launch", "update", "status"])
def test_nothing_starts_for_a_game_being_removed(window, monkeypatch, operation):
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window.controller, "start", lambda p, op, payload=None: started.append((p, op)) or True
    )
    window._busy["g"] = "remove"
    assert window._start("g", operation, silent=operation == "status") is False
    assert started == []
    assert bool(window.said) is (operation != "status")


@pytest.mark.parametrize("state", ["update_available", "installed"])
def test_no_automatic_download_starts_for_a_game_being_removed(window, monkeypatch, state):
    started: list[tuple[str, str]] = []
    for owner in (window.controller, window.predownloads):
        monkeypatch.setattr(owner, "is_busy", lambda _p: False)
        monkeypatch.setattr(
            owner, "start", lambda p, op, payload=None: started.append((p, op)) or True
        )
    monkeypatch.setattr(window, "_unofficial_accepted", lambda: True)
    monkeypatch.setattr(window, "_needs_notice", lambda _p: False)
    window._snapshot("g")["status"] = Status(
        state, version="1.0", data={"predownload_version": "2.0"}
    )
    window._busy["g"] = "remove"
    assert window._maybe_auto_update("g") is False
    assert started == []
    window._busy.pop("g")
    assert window._maybe_auto_update("g") is True
