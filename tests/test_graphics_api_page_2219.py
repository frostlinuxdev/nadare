# SPDX-License-Identifier: GPL-3.0-or-later
"""The Graphics API choice on the game page, for the games marked for it (#2219).

It is the same ``graphics_api`` profile setting the game's Settings shows (#1940), so the two
cannot disagree. The first choice is recommended.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication, QMessageBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import graphicsapi
from nadare.core.config import Config
from nadare.gui.game_view import GameView
from nadare.gui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


# ---- the table ---------------------------------------------------------------------------
def test_zzz_shows_the_choice_on_its_page():
    assert graphicsapi.page_choices("direct-zzz") == graphicsapi.choices("direct-zzz")
    assert [value for _label, value in graphicsapi.page_choices("direct-zzz")] == [
        "dx11",
        "dx12",
    ]
    for kind in ("direct-wuwa", "direct-endfield", "direct-pgr", "stellasora-yostar", "steam"):
        assert graphicsapi.page_choices(kind) == ()


def test_every_page_kind_is_in_the_table():
    for kind in graphicsapi.ON_PAGE:
        assert graphicsapi.choices(kind)


# ---- the page ----------------------------------------------------------------------------
@pytest.fixture
def view(qapp):
    page = GameView()
    page.set_profile("zzz", {"backend": "direct-zzz", "title": "ZZZ"})
    yield page
    page.deleteLater()
    qapp.processEvents()


def test_the_row_is_hidden_without_choices(view):
    view.set_graphics_api((), "auto")
    assert view.graphics_combo.isHidden() and view.graphics_label.isHidden()


def test_the_row_shows_the_saved_choice(view):
    view.set_graphics_api(graphicsapi.page_choices("direct-zzz"), "dx11")
    assert not view.graphics_combo.isHidden() and not view.graphics_label.isHidden()
    assert view.graphics_combo.currentData() == "dx11"
    assert view.graphics_combo.currentText() == "DirectX 11 (recommended)"


def test_a_stale_saved_value_shows_the_recommendation(view):
    view.set_graphics_api(graphicsapi.page_choices("direct-zzz"), "vulkan")
    assert view.graphics_combo.currentData() == "dx11"


def test_choosing_tells_the_window_and_setting_from_code_does_not(view):
    seen: list[str] = []
    view.graphics_api_chosen.connect(seen.append)
    view.set_graphics_api(graphicsapi.page_choices("direct-zzz"), "auto")
    assert seen == []
    assert view.graphics_combo.currentData() == "dx11"
    view.graphics_combo.setCurrentIndex(view.graphics_combo.findData("dx12"))
    assert seen == ["dx12"]


def test_the_choice_is_locked_while_the_game_runs(view):
    """A running game was started with the old switch; a new one applies at the next launch."""
    view.set_graphics_api(graphicsapi.page_choices("direct-zzz"), "auto")
    view._busy_op = "launch"
    view._refresh_actions()
    assert not view.graphics_combo.isEnabled()
    assert "stop the game" in view.graphics_combo.toolTip().lower()
    view._busy_op = None
    view._refresh_actions()
    assert view.graphics_combo.isEnabled()


# ---- the window --------------------------------------------------------------------------
def _window(tmp_path, backend="direct-zzz", **profile):
    config = Config.load(tmp_path / "config.json")
    config.profiles["zzz"] = {"backend": backend, "install_dir": str(tmp_path / "g"), **profile}
    window = MainWindow(config)
    window._current_profile = "zzz"
    window.game.set_profile("zzz", config.profiles["zzz"])
    return window


def _close(window, qapp):
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_opening_zzz_shows_its_saved_choice(qapp, tmp_path):
    window = _window(tmp_path, graphics_api="dx11")
    try:
        window._sync_graphics_api("zzz")
        assert not window.game.graphics_combo.isHidden()
        assert "newer" in window.game.graphics_combo.toolTip()
        assert window.game.graphics_combo.currentData() == "dx11"
    finally:
        _close(window, qapp)


def test_a_game_not_marked_shows_no_choice(qapp, tmp_path):
    window = _window(tmp_path, backend="direct-wuwa", graphics_api="dx11")
    try:
        window._sync_graphics_api("zzz")
        assert window.game.graphics_combo.isHidden()
    finally:
        _close(window, qapp)


def test_the_window_saves_the_choice_to_the_profile(qapp, tmp_path):
    window = _window(tmp_path)
    try:
        window._on_graphics_api_chosen("dx12")
        assert window.config.profiles["zzz"]["graphics_api"] == "dx12"
        assert Config.load(tmp_path / "config.json").profiles["zzz"]["graphics_api"] == "dx12"
        window._on_graphics_api_chosen("dx11")
        assert Config.load(tmp_path / "config.json").profiles["zzz"]["graphics_api"] == "dx11"
    finally:
        _close(window, qapp)


def test_a_value_the_game_does_not_offer_is_not_saved(qapp, tmp_path):
    window = _window(tmp_path, graphics_api="dx11")
    try:
        window._on_graphics_api_chosen("vulkan")
        assert window.config.profiles["zzz"]["graphics_api"] == "dx11"
    finally:
        _close(window, qapp)


def test_a_failed_save_puts_the_choice_back_and_says_so(qapp, tmp_path, monkeypatch):
    window = _window(tmp_path, graphics_api="dx11")
    warned: list[str] = []
    try:
        monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: warned.append(a[2]))
        monkeypatch.setattr(window.config, "save", lambda: (_ for _ in ()).throw(OSError("full")))
        window._sync_graphics_api("zzz")
        window._on_graphics_api_chosen("dx12")
        assert window.config.profiles["zzz"]["graphics_api"] == "dx11"
        assert window.game.graphics_combo.currentData() == "dx11"
        assert warned and "full" in warned[0]
    finally:
        _close(window, qapp)


def test_a_failed_save_of_a_first_choice_leaves_no_key(qapp, tmp_path, monkeypatch):
    window = _window(tmp_path)
    try:
        monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
        monkeypatch.setattr(window.config, "save", lambda: (_ for _ in ()).throw(OSError("full")))
        window._on_graphics_api_chosen("dx11")
        assert "graphics_api" not in window.config.profiles["zzz"]
    finally:
        _close(window, qapp)
