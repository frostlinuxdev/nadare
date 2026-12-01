# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The game page's row for a third-party patch tool (CPDD)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt6.QtWidgets import QApplication, QMessageBox
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import externalpatch, operation_policy
from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui import main_window, workers
from nadare.gui.game_view import GameView
from nadare.gui.main_window import MainWindow

TOOL = externalpatch.CPDD_EN
AZUR = {"backend": "azurpromilia-jp-yostar"}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(qapp):
    page = GameView()
    yield page
    page.close()
    page.deleteLater()


def _pick(view, key: str) -> None:
    """Choose a Language entry, as the user would (#2054)."""
    view.language_combo.setCurrentIndex(view.language_combo.findData(key))


class FakeBackend:
    def __init__(self, root: Path, kind: str = TOOL.kind) -> None:
        self.root = root
        self.kind = kind

    def install_dir(self) -> Path:
        return self.root

    def info(self, text: str) -> None:
        pass


# ---- the page -----------------------------------------------------------------------------
def test_the_row_shows_only_for_a_game_that_offers_a_tool(view):
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))
    view.set_external(())
    assert view.external_btn.isHidden()
    assert view.external_status.isHidden()

    view.set_external((TOOL,))
    assert not view.external_btn.isHidden()
    _pick(view, "cpdd-en:English")
    assert view.external_btn.text() == "Open CPDD…"


def test_the_line_says_what_is_in_the_game_and_that_launch_stays_in_nadare(view):
    """rc3 wording, kept in the Language row (#2054)."""
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))

    view.set_external((TOOL,), "none")
    assert view.external_status.isHidden()

    view.set_external((TOOL,), "applied")
    _pick(view, "cpdd-en:English")
    assert view.external_btn.text() == "Open CPDD…"
    assert view.external_status.text() == (
        "✓ Translated with CPDD. Press Launch as usual: CPDD does not need to be open. "
        "Open it again after a game update or to change the language."
    )

    view.set_external((TOOL,), "partial")
    assert view.external_status.text() == (
        "A game update put some Japanese text back. Open CPDD, apply your language "
        "again and close it, then press Launch."
    )

    view.set_external((TOOL,), "undone")
    assert view.external_status.text() == (
        "The Japanese files are back (a game update or Repair). Pick your language and "
        "apply it again to translate the game."
    )


def test_the_status_line_wraps_instead_of_widening_the_page(view):
    assert view.external_status.wordWrap()


def test_clicking_the_button_asks_the_window(view):
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))
    view.set_external((TOOL,))
    asked = []
    view.language_requested.connect(lambda *a: asked.append(a))
    _pick(view, "cpdd-en:English")
    view.external_btn.click()
    assert asked == [("azur", "cpdd-en:English")]


def test_the_button_waits_while_the_game_runs_or_another_task_runs(view):
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))
    view.set_external((TOOL,))
    _pick(view, "cpdd-en:English")
    assert view.external_btn.isEnabled()
    view.set_busy("update")
    assert not view.external_btn.isEnabled()
    view.set_status(Status(state="installed", running=True))
    view.set_external((TOOL,))
    assert not view.external_btn.isEnabled()


# ---- the window ---------------------------------------------------------------------------
def _window(tmp_path, monkeypatch, kind: str = TOOL.kind):
    config = Config.load(tmp_path / "config.json")
    root = tmp_path / "g"
    root.mkdir(exist_ok=True)
    config.profiles["azur"] = {**AZUR, "install_dir": str(root)}
    window = MainWindow(config)
    window._current_profile = "azur"
    window.game.set_profile("azur", config.profiles["azur"])
    window.game.set_status(Status(state="installed"))
    backend = FakeBackend(root, kind)
    monkeypatch.setattr(main_window.core_backends, "create", lambda *a, **k: backend)
    started = []
    monkeypatch.setattr(window, "_start", lambda *args: started.append(args) or True)
    return window, started


def _close(window, qapp):
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_the_window_reads_the_tools_the_backend_offers(qapp, tmp_path, monkeypatch):
    window, _ = _window(tmp_path, monkeypatch)
    try:
        window._sync_external("azur")
        assert not window.game.external_btn.isHidden()
        _pick(window.game, "cpdd-en:English")
        assert window.game.external_btn.text() == "Open CPDD…"
    finally:
        _close(window, qapp)

    other, _ = _window(tmp_path, monkeypatch, kind="arknights-yostar")
    try:
        other._sync_external("azur")
        assert other.game.external_btn.isHidden()
    finally:
        _close(other, qapp)


def test_cancel_asks_once_and_starts_no_worker(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    asked = []
    try:
        window._sync_external("azur")
        monkeypatch.setattr(
            window, "_confirm_external", lambda tool, hint="": asked.append(tool.id) or False
        )
        _pick(window.game, "cpdd-en:English")
        window.game.external_btn.click()
        assert asked == [TOOL.id]
        assert started == []
    finally:
        _close(window, qapp)


def test_run_it_starts_exactly_one_worker_with_the_tool_id(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    try:
        window._sync_external("azur")
        monkeypatch.setattr(window, "_confirm_external", lambda tool, hint="": True)
        _pick(window.game, "cpdd-en:English")
        window.game.external_btn.click()
        assert started == [("azur", "run_external_tool", TOOL.id)]
    finally:
        _close(window, qapp)


def test_the_consent_dialog_shows_the_notice_and_defaults_to_cancel(
    qapp, tmp_path, monkeypatch
):
    window, _ = _window(tmp_path, monkeypatch)
    boxes = []

    class FakeMessageBox:
        Icon = QMessageBox.Icon
        ButtonRole = QMessageBox.ButtonRole
        StandardButton = QMessageBox.StandardButton
        answer = "cancel"

        def __init__(self, icon, title, text, parent=None):
            self.icon, self.title, self.text = icon, title, text
            self.accept = None
            self.cancel = None
            self.default = None
            boxes.append(self)

        def addButton(self, button, role=None):
            if role == QMessageBox.ButtonRole.AcceptRole:
                self.accept = button
                return button
            self.cancel = button
            return button

        def setDefaultButton(self, button):
            self.default = button

        def exec(self):
            pass

        def clickedButton(self):
            return self.accept if type(self).answer == "run" else self.cancel

    try:
        monkeypatch.setattr(main_window, "QMessageBox", FakeMessageBox)
        boxes.clear()
        assert window._confirm_external(TOOL) is False
        box = boxes[-1]
        assert box.title == TOOL.title
        assert TOOL.notice in box.text
        assert box.accept == "Open CPDD"
        assert box.default == QMessageBox.StandardButton.Cancel

        FakeMessageBox.answer = "run"
        assert window._confirm_external(TOOL) is True
    finally:
        _close(window, qapp)


def test_the_row_is_read_again_after_the_tool_ran(qapp, tmp_path, monkeypatch):
    window, _ = _window(tmp_path, monkeypatch)
    seen = []
    try:
        monkeypatch.setattr(window, "_sync_external", lambda profile: seen.append(profile))
        window._on_busy("azur", "run_external_tool", False)
        assert seen == ["azur"]
    finally:
        _close(window, qapp)


# ---- the worker and the policy ------------------------------------------------------------
def test_the_worker_runs_the_tool_with_consent(tmp_path, monkeypatch):
    config = Config.load(tmp_path / "config.json")
    config.profiles["azur"] = {**AZUR, "install_dir": str(tmp_path / "g")}
    calls = []

    def fake_run(backend, tool_id, *, consent, **kwargs):
        calls.append((backend, tool_id, consent))
        return object()

    monkeypatch.setattr(workers.externalops, "run", fake_run)
    worker = workers.BackendWorker(config, "azur", "run_external_tool", payload=TOOL.id)
    backend = FakeBackend(tmp_path / "g")
    assert worker._dispatch(backend) == 0
    assert calls == [(backend, TOOL.id, True)]


def test_the_new_operation_holds_the_install_lock():
    policy = operation_policy.policy_for("run_external_tool")
    assert policy.resources == ("operation",)
    assert policy.locked
    assert policy.lock_scope == "profile"
    assert policy.mutating
    assert policy.wait_for_paused
    assert policy.reprobe
    assert "run_external_tool" in workers.OPERATIONS
    assert "run_external_tool" in workers.LOCKED_OPERATIONS
    assert "run_external_tool" in workers.MUTATING


def test_the_operation_lock_is_refused_while_an_install_holds_it(tmp_path):
    from nadare.core import process
    from nadare.core.backends import BackendError

    with process.OperationLock("external-game"):
        with pytest.raises(BackendError):
            with operation_policy.operation_lock("run_external_tool", "external-game"):
                pytest.fail("the tool ran while an install held the lock")
    with operation_policy.operation_lock("run_external_tool", "external-game"):
        pass


def test_a_tool_without_a_partial_hint_keeps_the_generic_line(view):
    import dataclasses

    plain = dataclasses.replace(TOOL, partial_hint="")
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))
    view.set_external((plain,), "partial")
    assert view.external_status.text() == (
        "Partly changed by CPDD. Open CPDD and choose Restore Japanese to undo it."
    )
