# SPDX-License-Identifier: GPL-3.0-or-later
"""The system tray icon (#2256): show the window, running games with Stop, Quit.

A fake ``QSystemTrayIcon`` stands in for the desktop's tray: the offscreen platform never has
one, which is also the "no tray" case (plain GNOME, gamescope).
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import yaml

try:  # pragma: no cover
    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import TOP_DEFAULTS, Config
from nadare.gui import notify
from nadare.gui.main_window import MainWindow
from nadare.gui.main_window_parts import tray

MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "packaging"
    / "flatpak"
    / "io.github.frostlinuxdev.Nadare.yml"
)


class _FakeTray(QObject):
    """Records what Nadare does with the tray icon."""

    activated = pyqtSignal(object)
    ActivationReason = QSystemTrayIcon.ActivationReason
    available = True
    made: list[_FakeTray] = []

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.tooltip = ""
        self.menu = None
        self.shown = False
        self.icon = None
        _FakeTray.made.append(self)

    @staticmethod
    def isSystemTrayAvailable() -> bool:  # noqa: N802 - Qt naming
        return _FakeTray.available

    def setIcon(self, icon) -> None:  # noqa: N802 - Qt naming
        self.icon = icon

    def setToolTip(self, text: str) -> None:  # noqa: N802 - Qt naming
        self.tooltip = text

    def setContextMenu(self, menu) -> None:  # noqa: N802 - Qt naming
        self.menu = menu

    def show(self) -> None:
        self.shown = True

    def hide(self) -> None:
        self.shown = False


class _FakeWorker:
    operation = "launch"

    def __init__(self) -> None:
        self.cancelled = False

    def isRunning(self) -> bool:  # noqa: N802 - Qt naming
        return not self.cancelled

    def cancel(self) -> None:
        self.cancelled = True

    def wait(self, ms: int) -> bool:  # noqa: N802 - Qt naming
        return True


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture
def sent(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        notify, "send", lambda summary, body="": calls.append((summary, body)) or True
    )
    return calls


@pytest.fixture
def with_tray(monkeypatch):
    _FakeTray.available = True
    _FakeTray.made = []
    monkeypatch.setattr(tray, "QSystemTrayIcon", _FakeTray)
    return _FakeTray


@pytest.fixture
def no_tray(monkeypatch):
    _FakeTray.available = False
    _FakeTray.made = []
    monkeypatch.setattr(tray, "QSystemTrayIcon", _FakeTray)
    return _FakeTray


def _window(tmp_path, qapp, **settings):
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.data.update(settings)
    config.add_profile("wuwa", backend="wine", title="Wuthering Waves")
    window = MainWindow(config)
    window.show()
    qapp.processEvents()
    return window


def _play(window) -> _FakeWorker:
    game = _FakeWorker()
    window.controller._workers["wuwa"] = game
    return game


def _teardown(window, qapp):
    window.controller._workers.clear()
    window._quit_after_games = False
    window._close_requested_by_signal = True
    window.close()
    QApplication.setQuitOnLastWindowClosed(True)
    window.deleteLater()
    qapp.processEvents()


def _menu_texts(window) -> list[str]:
    window._refresh_tray()
    return [a.text() for a in window._tray_menu.actions() if not a.isSeparator()]


def _action(window, text: str):
    window._refresh_tray()
    return next(a for a in window._tray_menu.actions() if a.text() == text)


# ---- no tray: exactly as before ----------------------------------------------------------------
def test_without_a_tray_there_is_no_icon_and_closing_with_a_game_still_notifies(
    tmp_path, qapp, no_tray, sent
):
    window = _window(tmp_path, qapp)
    game = _play(window)
    try:
        assert window._tray is None and no_tray.made == []
        window.close()
        qapp.processEvents()
        assert not window.isVisible() and not game.cancelled
        assert window._quit_after_games
        assert [s for s, _ in sent] == ["Nadare is still running"]
    finally:
        _teardown(window, qapp)


def test_without_a_tray_the_keep_setting_does_not_keep_nadare(tmp_path, qapp, no_tray):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    try:
        window.close()
        qapp.processEvents()
        assert window._closing  # really closed: nothing would bring the window back
    finally:
        _teardown(window, qapp)


# ---- the icon, its tooltip and its menu --------------------------------------------------------
def test_the_icon_is_shown_with_the_app_icon_and_a_plain_tooltip(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    try:
        icon = window._tray
        assert icon is with_tray.made[0] and icon.shown
        assert icon.icon is not None and not icon.icon.isNull()
        window._refresh_tray()
        assert icon.tooltip == "Nadare"
        assert icon.menu is window._tray_menu
    finally:
        _teardown(window, qapp)


def test_the_menu_and_tooltip_list_the_running_games(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    _play(window)
    try:
        assert _menu_texts(window) == ["Show Nadare", "Stop Wuthering Waves", "Quit Nadare"]
        assert window._tray.tooltip == "Nadare: Wuthering Waves is running"
    finally:
        _teardown(window, qapp)


def test_the_menu_without_games_has_show_and_quit(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    try:
        assert _menu_texts(window) == ["Show Nadare", "Quit Nadare"]
    finally:
        _teardown(window, qapp)


def test_tooltip_text_for_several_games():
    assert tray.tooltip_text([]) == "Nadare"
    assert tray.tooltip_text(["A"]) == "Nadare: A is running"
    assert tray.tooltip_text(["A", "B"]) == "Nadare: A and B are running"


def test_a_left_click_hides_a_shown_window_and_brings_a_hidden_one_back(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    try:
        window._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        qapp.processEvents()
        assert not window.isVisible()
        window._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        qapp.processEvents()
        assert window.isVisible()
    finally:
        _teardown(window, qapp)


def test_show_nadare_brings_the_window_back(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    try:
        window.hide()
        _action(window, "Show Nadare").trigger()
        qapp.processEvents()
        assert window.isVisible()
    finally:
        _teardown(window, qapp)


def test_stop_asks_first_and_then_stops_that_game(tmp_path, qapp, with_tray, monkeypatch):
    window = _window(tmp_path, qapp)
    _play(window)
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window, "_start", lambda profile, op, *a, **k: started.append((profile, op))
    )
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    asked: list[str] = []
    monkeypatch.setattr(
        tray.QMessageBox,
        "question",
        lambda _p, _t, text, *a, **k: asked.append(text) or answers.pop(0),
    )
    try:
        _action(window, "Stop Wuthering Waves").trigger()
        assert started == [] and "Stop Wuthering Waves?" in asked[0]
        _action(window, "Stop Wuthering Waves").trigger()
        assert started == [("wuwa", "stop")]
    finally:
        _teardown(window, qapp)


# ---- closing the window ------------------------------------------------------------------------
def test_closing_with_a_game_hides_to_the_tray_without_the_notification(
    tmp_path, qapp, with_tray, sent
):
    window = _window(tmp_path, qapp)
    game = _play(window)
    try:
        window.close()
        qapp.processEvents()
        assert not window.isVisible() and not game.cancelled
        assert sent == []  # the icon says it instead
        assert window._tray.shown
        assert window._quit_after_games  # setting off: Nadare still quits after the game
    finally:
        _teardown(window, qapp)


def test_closing_without_a_game_quits_when_the_setting_is_off(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp)
    try:
        window.close()
        qapp.processEvents()
        assert window._closing
        assert not window._tray.shown  # the icon goes with the window
    finally:
        _teardown(window, qapp)


def test_with_the_setting_closing_keeps_nadare_in_the_tray(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    try:
        window.close()
        qapp.processEvents()
        assert not window.isVisible() and not window._closing
        assert not window.controller._closed  # downloads and checks carry on
        assert not window._quit_after_games
        assert QApplication.quitOnLastWindowClosed() is False
        assert window._tray.shown
    finally:
        _teardown(window, qapp)


def test_with_the_setting_closing_during_a_game_does_not_quit_after_it(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    game = _play(window)
    try:
        window.close()
        qapp.processEvents()
        assert not window.isVisible() and not game.cancelled
        assert not window._quit_after_games
    finally:
        _teardown(window, qapp)


def test_a_signal_close_is_never_kept_in_the_tray(tmp_path, qapp, with_tray):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    try:
        window._request_close_from_signal()
        qapp.processEvents()
        assert window._closing
    finally:
        _teardown(window, qapp)


# ---- Quit ---------------------------------------------------------------------------------------
def test_quit_without_a_game_really_closes(tmp_path, qapp, with_tray, monkeypatch):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    asked = []
    monkeypatch.setattr(tray.QMessageBox, "question", lambda *a, **k: asked.append(a))
    try:
        window.hide()
        _action(window, "Quit Nadare").trigger()
        qapp.processEvents()
        assert window._closing and asked == []
    finally:
        _teardown(window, qapp)


def test_quit_with_a_game_asks_and_no_keeps_everything(tmp_path, qapp, with_tray, monkeypatch):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    _play(window)
    asked: list[str] = []
    monkeypatch.setattr(
        tray.QMessageBox,
        "question",
        lambda _p, _t, text, *a, **k: asked.append(text) or QMessageBox.StandardButton.No,
    )
    try:
        _action(window, "Quit Nadare").trigger()
        qapp.processEvents()
        assert "Wuthering Waves" in asked[0]
        assert window.isVisible() and not window._quit_after_games
    finally:
        _teardown(window, qapp)


def test_quit_with_a_game_and_yes_leaves_the_game_and_quits_after_it(
    tmp_path, qapp, with_tray, monkeypatch
):
    window = _window(tmp_path, qapp, keep_in_tray=True)
    game = _play(window)
    monkeypatch.setattr(
        tray.QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
    )
    try:
        _action(window, "Quit Nadare").trigger()
        qapp.processEvents()
        assert not window.isVisible() and not game.cancelled
        assert window._quit_after_games  # the keep setting does not hold Quit back
    finally:
        _teardown(window, qapp)


# ---- the setting and the Flatpak ----------------------------------------------------------------
def test_the_setting_is_off_by_default_and_settings_save_it(tmp_path, qapp, with_tray):
    assert TOP_DEFAULTS["keep_in_tray"] is False
    window = _window(tmp_path, qapp)
    try:
        window.open_settings()
        page = window.settings
        assert page.keep_in_tray.isEnabled()
        assert not page.keep_in_tray.isChecked()
        page.keep_in_tray.setChecked(True)
        page.save()
        assert window.config.data["keep_in_tray"] is True
        assert Config.load(tmp_path / "config.json").data["keep_in_tray"] is True
    finally:
        _teardown(window, qapp)


def test_the_setting_is_greyed_out_without_a_tray(tmp_path, qapp, no_tray):
    window = _window(tmp_path, qapp)
    try:
        window.open_settings()
        assert not window.settings.keep_in_tray.isEnabled()
    finally:
        _teardown(window, qapp)


def test_the_flatpak_may_reach_the_tray():
    manifest = yaml.safe_load(MANIFEST.read_text())
    assert "--talk-name=org.kde.StatusNotifierWatcher" in manifest["finish-args"]
