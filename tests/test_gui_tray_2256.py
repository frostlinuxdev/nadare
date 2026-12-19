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
from nadare.gui import notify, theme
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
        assert not window.settings.tray_icon.isEnabled()
    finally:
        _teardown(window, qapp)


def test_the_flatpak_may_reach_the_tray():
    manifest = yaml.safe_load(MANIFEST.read_text())
    assert "--talk-name=org.kde.StatusNotifierWatcher" in manifest["finish-args"]


# ---- the tray icon colour choice --------------------------------------------------------------
def _assert_monochrome(icon, rgb: tuple[int, int, int], size: int) -> None:
    """The snowflake alone in ``rgb``: the blue tile behind it is left out (#2281).

    Tinting the whole mark made a plain white or black square, since the tile is opaque.
    """
    image = icon.pixmap(size, size).toImage()
    assert image.width() == size and image.height() == size
    visible = 0
    for y in range(image.height()):
        for x in range(image.width()):
            pixel = image.pixelColor(x, y)
            if pixel.alpha() == 0:
                continue
            visible += 1
            assert (pixel.red(), pixel.green(), pixel.blue()) == rgb
    centre = image.pixelColor(size // 2, size // 2)
    assert centre.alpha() > 200  # the hub of the snowflake (edges are anti-aliased)
    # Inside the tile but between the arms: the tile corner and the gap left of the hub.
    for x, y in ((size * 0.12, size * 0.12), (size * 0.1, size * 0.5)):
        assert image.pixelColor(int(x), int(y)).alpha() == 0, (size, x, y)
    assert 0 < visible < size * size * 0.5


def _assert_colour_icon(icon, size: int = 32) -> None:
    image = icon.pixmap(size, size).toImage()
    expected = theme.app_icon().pixmap(size, size).toImage()
    assert image == expected


def test_a_monochrome_tray_icon_is_the_snowflake_in_one_colour(qapp):
    for mode, rgb in (("light", (255, 255, 255)), ("dark", (0, 0, 0))):
        icon = theme.monochrome_icon(mode)
        assert not icon.isNull()
        assert sorted(size.width() for size in icon.availableSizes()) == [
            16, 22, 24, 32, 48, 64
        ]
        for size in (16, 22, 24, 32, 48, 64):
            _assert_monochrome(icon, rgb, size)


@pytest.mark.parametrize(
    ("stored", "rgb"),
    [("light", (255, 255, 255)), ("dark", (0, 0, 0))],
)
def test_the_tray_uses_the_stored_icon_choice_at_start(tmp_path, qapp, with_tray, stored, rgb):
    window = _window(tmp_path, qapp, tray_icon=stored)
    try:
        _assert_monochrome(window._tray.icon, rgb, 32)
        _assert_colour_icon(window.windowIcon())
    finally:
        _teardown(window, qapp)


def test_changing_the_tray_icon_setting_updates_the_running_tray_at_once(
    tmp_path, qapp, with_tray
):
    window = _window(tmp_path, qapp)
    try:
        _assert_colour_icon(window._tray.icon)
        window.open_settings()
        page = window.settings
        assert [
            page.tray_icon.itemData(i) for i in range(page.tray_icon.count())
        ] == ["colour", "light", "dark"]
        assert [
            page.tray_icon.itemText(i) for i in range(page.tray_icon.count())
        ] == ["Colour", "Monochrome light", "Monochrome dark"]
        assert page.tray_icon.currentData() == "colour"
        page.tray_icon.setCurrentIndex(page.tray_icon.findData("light"))
        page.save()
        assert window.config.data["tray_icon"] == "light"
        assert Config.load(tmp_path / "config.json").data["tray_icon"] == "light"
        _assert_monochrome(window._tray.icon, (255, 255, 255), 32)
        _assert_colour_icon(window.windowIcon())
        window.open_settings()
        assert window.settings.tray_icon.currentData() == "light"
        window.settings.tray_icon.setCurrentIndex(window.settings.tray_icon.findData("dark"))
        window.settings.save()
        assert window.config.data["tray_icon"] == "dark"
        _assert_monochrome(window._tray.icon, (0, 0, 0), 32)
    finally:
        _teardown(window, qapp)


@pytest.mark.parametrize("stored", [None, "purple", ""])
def test_missing_or_unknown_tray_icon_choice_falls_back_to_colour(
    tmp_path, qapp, with_tray, stored
):
    settings = {} if stored is None else {"tray_icon": stored}
    assert tray.tray_icon_choice(stored) == "colour"
    window = _window(tmp_path, qapp, **settings)
    try:
        _assert_colour_icon(window._tray.icon)
        window.open_settings()
        assert window.settings.tray_icon.currentData() == "colour"
    finally:
        _teardown(window, qapp)
