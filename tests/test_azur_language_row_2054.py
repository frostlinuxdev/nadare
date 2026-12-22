# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2054: the game page's Language row (CPDD and torikushiii) and the KiboTL pause."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import externalpatch, operation_policy
from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui import main_window, workers
from nadare.gui.game_view import GameView
from nadare.gui.main_window import MainWindow

CPDD = externalpatch.CPDD_EN
TORI = externalpatch.TORIKUSHIII_EN
TOOLS = (CPDD, TORI)
AZUR = {"backend": "azurpromilia-jp-yostar"}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(qapp):
    page = GameView()
    page.set_profile("azur", AZUR)
    page.set_status(Status(state="installed"))
    yield page
    page.close()
    page.deleteLater()


def _items(view) -> list[tuple[str, str]]:
    combo = view.language_combo
    return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]


def _pick(view, key: str) -> None:
    combo = view.language_combo
    combo.setCurrentIndex(combo.findData(key))


# ---- the list -----------------------------------------------------------------------------
def test_the_list_names_each_language_and_its_patcher(view):
    view.set_external(TOOLS)
    assert _items(view) == [
        ("Japanese (original)", "ja"),
        ("English and other languages · CPDD (recommended)", "cpdd-en:English"),
        ("English · torikushiii", "torikushiii-en:English"),
    ]
    assert view.language_label.text() == "Language"
    assert "show in English" in view.language_combo.toolTip()


def test_the_row_is_hidden_for_other_games_and_uninstalled_ones(view):
    view.set_external(())
    assert view.language_combo.isHidden() and view.language_label.isHidden()
    view.set_status(Status(state="not_installed"))
    view.set_external(TOOLS)
    assert view.language_combo.isHidden()


def test_the_list_shows_what_the_game_holds(view):
    view.set_external(TOOLS)
    # Nothing applied yet: start on the default translation, ready to press.
    assert view.language_combo.currentData() == "cpdd-en:English"
    assert view.external_btn.isEnabled() and view.external_btn.text() == "Open CPDD…"
    view.set_external(TOOLS, "applied", active=TORI.id)
    assert view.language_combo.currentData() == "torikushiii-en:English"
    view.set_external(TOOLS, "applied", active=CPDD.id)
    assert view.language_combo.currentData() == "cpdd-en:English"


def test_another_choice_the_user_picked_stays_picked(view):
    view.set_external(TOOLS, "applied", active=CPDD.id)
    _pick(view, "torikushiii-en:English")
    view.set_external(TOOLS, "applied", active=CPDD.id)
    assert view.language_combo.currentData() == "torikushiii-en:English"


# ---- the button ---------------------------------------------------------------------------
def test_the_button_follows_the_choice(view):
    view.set_external(TOOLS)
    _pick(view, "ja")
    assert not view.external_btn.isEnabled()  # Japanese is already in the game
    _pick(view, "cpdd-en:English")
    assert view.external_btn.text() == "Open CPDD…" and view.external_btn.isEnabled()
    _pick(view, "torikushiii-en:English")
    assert view.external_btn.text() == "Apply" and view.external_btn.isEnabled()


def test_torikushiii_applied_offers_restore_and_no_second_apply(view):
    view.set_external(TOOLS, "applied", active=TORI.id)
    assert not view.external_btn.isEnabled()
    _pick(view, "ja")
    assert view.external_btn.text() == "Restore Japanese" and view.external_btn.isEnabled()
    view.set_external(TOOLS, "partial", active=TORI.id)
    _pick(view, "torikushiii-en:English")
    assert view.external_btn.text() == "Apply again" and view.external_btn.isEnabled()


def test_with_cpdd_in_place_japanese_goes_through_cpdd(view):
    view.set_external(TOOLS, "applied", active=CPDD.id)
    _pick(view, "ja")
    assert view.external_btn.text() == "Open CPDD…" and view.external_btn.isEnabled()


def test_the_button_waits_while_the_game_or_a_task_runs(view):
    view.set_external(TOOLS)
    _pick(view, "cpdd-en:English")
    view.set_busy("update")
    assert not view.external_btn.isEnabled()
    view.finish("update", 0)
    view.set_status(Status(state="installed", running=True))
    view.set_external(TOOLS)
    _pick(view, "cpdd-en:English")
    assert not view.external_btn.isEnabled()
    assert not view.language_combo.isEnabled()


def test_clicking_asks_the_window_with_the_choice(view):
    view.set_external(TOOLS)
    asked = []
    view.language_requested.connect(lambda *a: asked.append(a))
    _pick(view, "torikushiii-en:English")
    view.external_btn.click()
    assert asked == [("azur", "torikushiii-en:English")]


def test_status_line_and_patch_lock_name_the_tool_in_place(view):
    view.set_patch(False)
    view.set_external(TOOLS, "applied", active=TORI.id)
    assert "torikushiii" in view.external_status.text()
    assert not view.patch_switch.isEnabled()
    assert "Japanese (original)" in view.patch_switch.toolTip()


def test_kibotl_on_shows_in_the_language_row_and_every_entry_takes_it_out(view):
    """#2054: KiboTL is retired. The row says so, and any choice removes it first."""
    view.set_patch(True, paused="retired")
    view.set_external(TOOLS)
    assert view.patch_switch.isHidden()
    assert "KiboTL" in view.external_status.text()
    assert view.language_combo.currentData() == "cpdd-en:English"  # not "ja": that is no change
    for key in ("cpdd-en:English", "torikushiii-en:English"):
        _pick(view, key)
        assert view.external_btn.isEnabled()
        assert "KiboTL" in view.external_btn.toolTip()
    _pick(view, "ja")
    assert view.external_btn.isEnabled()
    assert view.external_btn.text() == "Restore Japanese"
    assert "KiboTL" in view.external_btn.toolTip()


def test_the_kibotl_switch_is_gone_from_a_page_with_the_language_row(view):
    view.set_patch(False, paused="retired")
    view.set_external(TOOLS)
    assert view.patch_switch.isHidden()
    assert view.patch_update_btn.isHidden()
    _pick(view, "ja")
    assert not view.external_btn.isEnabled()  # already Japanese


# ---- the window ---------------------------------------------------------------------------
class FakeBackend:
    kind = TORI.kind

    def __init__(self, root: Path) -> None:
        self.root = root

    def install_dir(self) -> Path:
        return self.root

    def info(self, text: str) -> None:
        pass


def _drain_startup_probes() -> None:
    """Let the status probes the window starts on creation land before the page is seeded.

    On a slow CI run a late probe overwrote the seeded "installed" status (hiding the Language
    row) and asked for game art through the stubbed ``_start`` (#2585). The workers have no Qt
    parent (#2389), so they are found among live QThreads; see test_auto_update_2375.
    """
    import gc

    from PyQt6.QtCore import QThread, QThreadPool

    QThreadPool.globalInstance().waitForDone(5000)
    for obj in gc.get_objects():
        if isinstance(obj, QThread) and obj.isRunning():
            obj.wait(5000)
    QApplication.processEvents()


def _window(tmp_path, monkeypatch, states: dict[str, str] | None = None):
    config = Config.load(tmp_path / "config.json")
    root = tmp_path / "g"
    root.mkdir(exist_ok=True)
    config.profiles["azur"] = {**AZUR, "install_dir": str(root)}
    window = MainWindow(config)
    _drain_startup_probes()
    window._current_profile = "azur"
    window.game.set_profile("azur", config.profiles["azur"])
    window.game.set_status(Status(state="installed"))
    monkeypatch.setattr(main_window.core_backends, "create", lambda *a, **k: FakeBackend(root))
    from nadare.core import externalops

    monkeypatch.setattr(
        externalops, "status", lambda backend, tool_id: (states or {}).get(tool_id, "none")
    )
    started = []

    def fake_start(*args, silent=False, **_kwargs):
        # Background starts (status, art) can run while the wait below processes events, and
        # on a machine without cached art the page asks for it (#2585 CI): only starts a user
        # action makes are recorded.
        if not silent:
            started.append(args)
        return True

    monkeypatch.setattr(window, "_start", fake_start)
    window._sync_external("azur")
    # Wait for the asynchronous installed-file check and its queued row update (#2585).
    from PyQt6.QtCore import QThreadPool

    for _ in range(2):
        assert QThreadPool.globalInstance().waitForDone(5000)
        QApplication.processEvents()
    return window, started


def _close(window, qapp):
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_the_window_finds_the_tool_in_place(qapp, tmp_path, monkeypatch):
    window, _ = _window(tmp_path, monkeypatch, {TORI.id: "partial"})
    try:
        assert window.game.language_combo.currentData() == "torikushiii-en:English"
        assert window.game._external_state == "partial"
    finally:
        _close(window, qapp)


def test_cpdd_runs_after_its_notice_says_to_pick_a_language_there(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    hints = []
    try:
        monkeypatch.setattr(
            window, "_confirm_external", lambda tool, hint="": hints.append(hint) or True
        )
        window._on_language_requested("azur", "cpdd-en:English")
        assert started == [("azur", "run_external_tool", CPDD.id)]
        assert "English or another language" in hints[0] and "show in English" in hints[0]
    finally:
        _close(window, qapp)


def test_cancel_starts_nothing(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(window, "_confirm_external", lambda tool, hint="": False)
        window._on_language_requested("azur", "torikushiii-en:English")
        assert started == []
    finally:
        _close(window, qapp)


def test_japanese_restores_torikushiii_headless(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch, {TORI.id: "applied"})
    try:
        monkeypatch.setattr(window, "_confirm_restore", lambda tool: True)
        window._on_language_requested("azur", "ja")
        assert started == [("azur", "restore_external_tool", TORI.id)]
    finally:
        _close(window, qapp)


def test_japanese_with_cpdd_in_place_opens_cpdd(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch, {CPDD.id: "applied"})
    hints = []
    try:
        monkeypatch.setattr(
            window, "_confirm_external", lambda tool, hint="": hints.append(hint) or True
        )
        window._on_language_requested("azur", "ja")
        assert started == [("azur", "run_external_tool", CPDD.id)]
        assert "Restore Japanese" in hints[0]
    finally:
        _close(window, qapp)


def test_japanese_with_kibotl_on_removes_kibotl(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    asked = []
    try:
        window.game.set_patch(True, paused="retired")
        monkeypatch.setattr(window, "_confirm_kibotl_removal", lambda: asked.append(1) or True)
        window._on_language_requested("azur", "ja")
        assert asked == [1]
        assert started == [("azur", "remove_patch", "kibotl-en")]
    finally:
        _close(window, qapp)


def test_a_language_with_kibotl_on_says_it_goes_first(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch)
    hints = []
    try:
        window.game.set_patch(True, paused="retired")
        monkeypatch.setattr(
            window, "_confirm_external", lambda tool, hint="": hints.append(hint) or True
        )
        window._on_language_requested("azur", "torikushiii-en:English")
        assert started == [("azur", "run_external_tool", TORI.id)]
        assert "KiboTL" in hints[0]
    finally:
        _close(window, qapp)


@pytest.mark.parametrize("in_game, shown", [((), False), (("kibotl-en",), True)])
def test_a_stale_kibotl_record_does_not_show(qapp, tmp_path, monkeypatch, in_game, shown):
    """A game update already replaced KiboTL's files: the row says nothing about it."""
    from nadare.core import patchops

    window, _ = _window(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(patchops, "recorded", lambda backend: ("kibotl-en",))
        monkeypatch.setattr(patchops, "in_place_ids", lambda backend: in_game)
        monkeypatch.setattr(patchops, "is_outdated", lambda backend, spec: False)
        monkeypatch.setattr(patchops, "page_note", lambda backend, spec: "")
        window._sync_patch("azur")
        assert window.game._patch_applied is shown
        assert ("KiboTL" in window.game.external_status.text()) is shown
    finally:
        _close(window, qapp)


def test_the_worker_restores(tmp_path, monkeypatch):
    config = Config.load(tmp_path / "config.json")
    config.profiles["azur"] = {**AZUR, "install_dir": str(tmp_path / "g")}
    calls = []
    monkeypatch.setattr(
        workers.externalops, "restore", lambda backend, tool_id, **k: calls.append(tool_id)
    )
    worker = workers.BackendWorker(config, "azur", "restore_external_tool", payload=TORI.id)
    assert worker._dispatch(FakeBackend(tmp_path / "g")) == 0
    assert calls == [TORI.id]


def test_the_restore_operation_holds_the_install_lock():
    policy = operation_policy.policy_for("restore_external_tool")
    assert policy.locked and policy.mutating and policy.reprobe
    assert policy.lock_scope == "profile"
    assert "restore_external_tool" in workers.LOCKED_OPERATIONS


# ---- #2059 review ---------------------------------------------------------------------------
def test_a_translation_a_game_update_undid_is_offered_again(view):
    view.set_external(TOOLS, "undone", active=TORI.id)
    assert view.language_combo.currentData() == "torikushiii-en:English"
    assert view.external_btn.isEnabled() and view.external_btn.text() == "Apply"
    assert "Japanese files are back" in view.external_status.text()


def test_japanese_over_an_undone_translation_keeps_japanese_and_hides_the_line(view):
    view.set_external(TOOLS, "undone", active=CPDD.id)
    _pick(view, "ja")
    assert view.external_btn.text() == "Keep Japanese" and view.external_btn.isEnabled()
    assert view.external_status.isHidden()


def test_a_refresh_with_nothing_changed_keeps_the_users_pick(view):
    view.set_external(TOOLS, "applied", active=CPDD.id)
    _pick(view, "ja")
    view.set_patch(False)  # the patch index refreshed in the background
    view.set_external(TOOLS, "applied", active=CPDD.id)
    assert view.language_combo.currentData() == "ja"
    view.set_external(TOOLS, "applied", active=TORI.id)  # the game holds something else now
    assert view.language_combo.currentData() == "torikushiii-en:English"


def test_keep_japanese_forgets_the_undone_record(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch, {CPDD.id: "undone"})
    try:
        window._on_language_requested("azur", "ja")
        assert started == [("azur", "restore_external_tool", CPDD.id)]
    finally:
        _close(window, qapp)


def test_the_notice_button_says_what_happens(qapp, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    window, _ = _window(tmp_path, monkeypatch)
    labels = []

    class Box:
        Icon = QMessageBox.Icon
        ButtonRole = QMessageBox.ButtonRole
        StandardButton = QMessageBox.StandardButton

        def __init__(self, *a, **k):
            pass

        def addButton(self, button, role=None):
            if role == QMessageBox.ButtonRole.AcceptRole:
                labels.append(button)
            return button

        def setDefaultButton(self, button):
            pass

        def exec(self):
            pass

        def clickedButton(self):
            return None

    try:
        monkeypatch.setattr(main_window, "QMessageBox", Box)
        window._confirm_external(TORI)
        window._confirm_external(CPDD)
        assert labels == ["Run it", "Open CPDD"]
    finally:
        _close(window, qapp)


def test_an_undone_torikushiii_is_offered_again_when_the_page_opens(view):
    """The window reads the overlay first, then the tools (Neon re-check, #2059)."""
    view.set_profile("azur", AZUR)
    view.set_status(Status(state="installed"))
    view.set_patch(False)
    view.set_external(TOOLS, "undone", active=TORI.id)
    assert view.language_combo.currentData() == "torikushiii-en:English"


# ---- CPDD -> torikushiii in one press (#2054) -------------------------------------------
def test_torikushiii_can_be_picked_while_cpdd_is_in_the_game(view):
    view.set_external(TOOLS, "applied", active=CPDD.id)
    _pick(view, "torikushiii-en:English")
    assert view.external_btn.isEnabled() and view.external_btn.text() == "Apply"
    assert "Restore Japanese" in view.external_btn.toolTip()


def test_the_window_opens_cpdd_to_restore_then_applies_torikushiii(qapp, tmp_path, monkeypatch):
    window, started = _window(tmp_path, monkeypatch, {CPDD.id: "applied"})
    hints = []
    try:
        monkeypatch.setattr(
            window, "_confirm_external", lambda tool, hint="": hints.append(hint) or True
        )
        window._on_language_requested("azur", "torikushiii-en:English")
        assert started == [("azur", "run_external_tool", TORI.id)]
        assert "Restore Japanese" in hints[0] and "CPDD" in hints[0]
    finally:
        _close(window, qapp)
