# SPDX-License-Identifier: GPL-3.0-or-later
"""The sidebar has two widths: the games' names, or their icons alone."""

import json

import pytest
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QEnterEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from nadare.core.config import TOP_DEFAULTS, Config
from nadare.gui import rail
from nadare.gui.library import LibraryPage
from nadare.gui.main_window import MainWindow
from nadare.gui.rail import RAIL_WIDTH, WIDE_FROM, WIDE_WIDTH
from nadare.gui.sidebar import SidebarGames
from nadare.gui.theme import STYLESHEET, scaled

LONG = "A game with a name that is far too long for any sidebar to show"


@pytest.fixture
def window(tmp_path, qapp):
    made = []

    def make(width=1280, sidebar_names=True):
        config = Config.load(tmp_path / "config.json")
        if sidebar_names is not None:
            config.data["sidebar_names"] = sidebar_names
        config.data["profiles"] = {
            "one": {"backend": "wine", "title": "One"},
            "long": {"backend": "wine", "title": LONG},
        }
        win = MainWindow(config)
        win.resize(width, 800)
        win.show()
        qapp.processEvents()
        made.append(win)
        return win

    yield make
    for win in made:
        win.close()
        win.deleteLater()
    qapp.processEvents()


def _is_wide(win):
    parts = [win.brand, win.sidebar_games, win.library_button, win.store_button]
    parts += [win.sidebar_games.row(name) for name in win.sidebar_games.profiles()]
    states = {part.wide for part in parts}
    assert states == {win.rail.wide}, "every part of the sidebar changes together"
    assert win.rail.width() == scaled(WIDE_WIDTH if win.rail.wide else RAIL_WIDTH)
    assert win.game.hero.art_inset == win.rail.width(), "the art runs on under the sidebar"
    return win.rail.wide


def test_icons_alone_are_the_default(window):
    assert TOP_DEFAULTS["sidebar_names"] is False
    assert not _is_wide(window(sidebar_names=None))


def _set_names(win, shown, qapp) -> None:
    """A click on the button at the top of the sidebar, if it is not so already."""
    if win.rail.wide is not shown:
        QTest.mouseClick(win.brand.toggle, Qt.MouseButton.LeftButton)
    qapp.processEvents()


def test_the_button_at_the_top_changes_it_at_once_and_is_kept(window, tmp_path, qapp):
    win = window()
    for shown in (False, True):
        _set_names(win, shown, qapp)
        assert _is_wide(win) is shown
        assert Config.load(tmp_path / "config.json").data["sidebar_names"] is shown


def test_a_choice_that_cannot_be_saved_still_changes_the_sidebar(window, monkeypatch, qapp):
    win = window()

    def full() -> None:
        raise OSError("no space left")

    monkeypatch.setattr(win.config, "save", full)
    _set_names(win, False, qapp)
    assert not _is_wide(win)


def test_the_button_stands_beside_the_name_and_then_on_the_mark(window, qapp):
    win = window()
    toggle, brand = win.brand.toggle, win.brand
    assert toggle.isVisible() and toggle.accessibleName() == toggle.toolTip() != ""
    said = toggle.toolTip()
    name = win.wordmark.mapTo(brand, win.wordmark.rect().topLeft()).x()
    assert toggle.x() >= name + win.wordmark.sizeHint().width(), "clear of the name"
    assert brand.rect().contains(toggle.geometry())
    _set_names(win, False, qapp)
    assert toggle.geometry() == win.brand_mark.geometry()
    assert toggle.toolTip() == toggle.accessibleName() != said


def test_the_mark_turns_into_the_button_under_the_pointer(window, qapp):
    win = window(sidebar_names=False)
    toggle = win.brand.toggle
    plain = win.brand.grab().toImage()
    QApplication.sendEvent(toggle, _enter())
    toggle.setDown(True)
    assert win.brand.grab().toImage() != plain
    toggle.setDown(False)


def test_the_focus_of_an_opened_window_leaves_the_mark_alone(window):
    win = window(sidebar_names=False)
    plain = win.brand.grab().toImage()
    for reason, same in (
        (Qt.FocusReason.ActiveWindowFocusReason, True),
        (Qt.FocusReason.TabFocusReason, False),
    ):
        win.activateWindow()
        win.store_button.setFocus()
        win.brand.toggle.setFocus(reason)
        assert win.brand.toggle.hasFocus()
        assert (win.brand.grab().toImage() == plain) is same


def test_a_window_too_narrow_for_names_has_no_button(window, qapp):
    win = window(width=scaled(WIDE_FROM) - 1)
    assert not win.brand.toggle.isVisible()
    win.resize(scaled(WIDE_FROM), 800)
    qapp.processEvents()
    assert win.brand.toggle.isVisible()


def test_the_saved_choice_is_used_at_start(window):
    assert not _is_wide(window(sidebar_names=False))
    assert _is_wide(window(sidebar_names=True))


def test_a_narrow_window_shows_icons_and_keeps_the_choice(window, qapp):
    win = window(width=scaled(WIDE_FROM) - 1)
    assert not _is_wide(win)
    assert win.config.data["sidebar_names"] is True
    win.resize(scaled(WIDE_FROM), 800)
    qapp.processEvents()
    assert _is_wide(win)


def test_everything_stays_inside_the_sidebar(window, qapp):
    win = window()
    for _ in range(2):
        for part in (win.brand, win.library_button, win.settings_button):
            left = part.mapTo(win.rail, part.rect().topLeft()).x()
            assert left >= 0 and left + part.width() <= win.rail.width()
        for label in (win.wordmark, win.brand_cjk, win.beta_pill) if win.rail.wide else ():
            assert label.width() >= label.sizeHint().width(), label.text()
        for name in win.sidebar_games.profiles():
            row = win.sidebar_games.row(name)
            assert row.rect().contains(row.icon.geometry())
        _set_names(win, not win.rail.wide, qapp)


def test_a_name_that_does_not_fit_is_shown_whole_at_the_pointer(window):
    games = window().sidebar_games
    assert games.row("long").name_is_cut()
    assert LONG in games.row("long").toolTip().replace("\xa0", " ")
    assert not games.row("one").name_is_cut()


def test_a_game_added_later_follows_the_width(window):
    win = window(sidebar_names=False)
    profiles = dict(win.config.profiles, new={"backend": "wine", "title": "New"})
    win.sidebar_games.set_profiles(profiles)
    assert not win.sidebar_games.row("new").wide


@pytest.mark.parametrize("wide", [True, False])
def test_the_open_game_is_scrolled_into_view(qapp, wide) -> None:
    games = SidebarGames()
    games.set_wide(wide)
    games.set_profiles({f"g{n:02}": {"title": f"Game {n:02}"} for n in range(30)})
    games.resize(216 if wide else 80, 300)
    games.show()
    qapp.processEvents()
    games.set_active("g29")
    qapp.processEvents()
    row = games.row("g29")
    view = games.scroll.viewport()
    top = row.mapTo(view, row.rect().topLeft()).y()
    assert 0 <= top and top + row.height() <= view.height()
    games.set_wide(not wide)
    qapp.processEvents()
    top = row.mapTo(view, row.rect().topLeft()).y()
    assert 0 <= top and top + row.height() <= view.height()
    games.close()


def test_the_beta_pill_has_air_around_its_text_after_each_change(window, qapp) -> None:
    win = window()
    win.setStyleSheet(STYLESHEET)
    qapp.processEvents()
    for _ in range(2):
        assert win.beta_pill.contentsRect().x() >= 5
        assert win.beta_pill.width() >= win.beta_pill.sizeHint().width()
        _set_names(win, False, qapp)
        _set_names(win, True, qapp)


def test_icons_alone_have_no_words(window, qapp) -> None:
    win = window(sidebar_names=False)
    texts = (win.wordmark, win.brand_cjk, win.beta_pill)
    assert win.brand_mark.isVisible()
    assert not any(label.isVisible() for label in texts)
    mark = win.brand_mark.mapTo(win.rail, win.brand_mark.rect().center()).x()
    assert abs(mark - win.rail.width() // 2) <= 1
    assert win.version_label.isVisible(), "a screenshot always says the version"
    # What the mark stands for is said at the pointer.
    assert "beta" in win.brand_mark.toolTip()
    _set_names(win, True, qapp)
    assert all(label.isVisible() for label in texts)


def test_an_icon_alone_says_its_name_at_the_pointer(window, monkeypatch) -> None:
    said = []
    monkeypatch.setattr(rail, "show_name", lambda _widget, text: said.append(text))
    for names in (False, True):
        win = window(sidebar_names=names)
        QApplication.sendEvent(win.store_button, _enter())
    assert said == ["Store"], "beside a written name it would be said twice"


def _enter() -> QEnterEvent:
    return QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5))


def test_the_library_has_the_name_when_the_sidebar_has_not(window, qapp) -> None:
    win = window(sidebar_names=False)
    win.show_library()
    qapp.processEvents()
    brand = win.library.brand
    texts = [label.text() for label in (brand.word, brand.cjk, brand.beta)]
    assert texts == ["NADARE", "雪崩", "BETA"]
    for shown in (True, False):
        _set_names(win, shown, qapp)
        assert brand.isVisible() is not shown, "it is on the window once"


@pytest.mark.parametrize("width", [880, 1280])
def test_the_name_on_the_library_is_clear_of_the_search(window, qapp, width) -> None:
    win = window(width=width, sidebar_names=False)
    win.show_library()
    qapp.processEvents()
    brand, bar = win.library.brand, win.library.tool_bar
    assert brand.isVisible()
    assert not brand.geometry().intersects(bar.geometry())
    assert brand.width() >= brand.sizeHint().width()
    assert abs(brand.geometry().center().y() - bar.geometry().center().y()) <= 1


def test_the_name_goes_when_there_is_no_room_for_it(qapp) -> None:
    page = LibraryPage()
    page.resize(500, 700)
    page.show()
    qapp.processEvents()
    assert not page.brand.isVisible()
    page.resize(1000, 700)
    qapp.processEvents()
    assert page.brand.isVisible()
    page.close()
    page.deleteLater()


def test_an_older_settings_file_does_not_gain_the_key_by_itself(tmp_path):
    """Absent until chosen, as the other optional settings; a choice stays, also back to icons."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"schema": 1, "profiles": {}}), encoding="utf-8")

    def saved(key="dismissed_update", value="x"):
        config = Config.load(path)
        config.data[key] = value
        config.save()
        return json.loads(path.read_text(encoding="utf-8"))

    assert "sidebar_names" not in saved()
    assert saved("sidebar_names", True)["sidebar_names"] is True
    assert saved()["sidebar_names"] is True
    assert saved("sidebar_names", False)["sidebar_names"] is False
