# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The rail with many games: what is on top, where the line is, and a double click plays."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import QPoint, Qt  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402

from nadare.core.backends import Status  # noqa: E402
from nadare.gui.library import LibraryPage  # noqa: E402
from nadare.gui.sidebar import SidebarGames  # noqa: E402

GAMES = {
    "alpha": "not_installed",
    "beta": "installed",
    "delta": "installed",
    "gamma": "not_installed",
    "omega": "installed",
    "zeta": "installed",
}


def _profiles(favourites=()):
    return {
        n: {"backend": "wine", "title": n.title(), "favourite": n in favourites} for n in GAMES
    }


@pytest.fixture
def rail(qapp):
    side = SidebarGames()
    side.resize(80, 700)
    side.set_profiles(
        _profiles(("gamma", "zeta")), {n: Status(state) for n, state in GAMES.items()}
    )
    side.show()
    qapp.processEvents()
    yield side
    side.close()
    side.deleteLater()


def _line(side):
    """How many games are above the line, or ``None`` when it is hidden."""
    if side.divider.isHidden():
        return None
    return side._rows_layout.indexOf(side.divider)


def test_favourites_lead_the_installed_games_and_the_others(rail):
    assert rail.profiles() == ["zeta", "beta", "delta", "omega", "gamma", "alpha"]


def test_a_running_game_comes_before_the_favourites(rail):
    rail.set_status("omega", Status("running", running=True))
    assert rail.profiles()[:3] == ["omega", "zeta", "beta"]


def test_the_library_has_the_same_order(rail):
    page = LibraryPage()
    page._statuses = {n: Status(state) for n, state in GAMES.items()}
    assert page._ordered(_profiles(("gamma", "zeta"))) == rail.profiles()
    page.deleteLater()


def test_a_line_separates_the_games_that_are_not_installed(rail):
    assert _line(rail) == 4
    rail.set_status("alpha", Status("installed"))
    assert _line(rail) == 5
    rail.set_status("gamma", Status("installed"))
    assert _line(rail) is None


def test_no_line_without_installed_games_or_while_a_state_is_unknown(qapp):
    side = SidebarGames()
    side.set_profiles(_profiles())
    assert _line(side) is None
    side.set_status("beta", Status("installed"))
    assert _line(side) is None  # the others have not reported yet
    side.set_profiles(_profiles(), {n: Status("not_installed") for n in GAMES})
    assert _line(side) is None
    side.deleteLater()


def test_the_line_follows_the_last_state_even_when_the_order_stays(qapp):
    side = SidebarGames()
    side.set_profiles({n: _profiles()[n] for n in ("beta", "gamma")})
    side.set_status("beta", Status("installed"))
    assert _line(side) is None
    side.set_status("gamma", Status("not_installed"))
    assert _line(side) == 1
    side.deleteLater()


def _signals(side):
    seen = []
    side.open_game.connect(lambda name: seen.append(("open", name)))
    side.play_game.connect(lambda name: seen.append(("play", name)))
    return seen


def _double_click(row, button=Qt.MouseButton.LeftButton):
    at = QPoint(row.width() // 2, row.height() // 2)
    QTest.mouseClick(row, button, Qt.KeyboardModifier.NoModifier, at)
    # A mouse ends a double click with a release; mouseDClick leaves it out.
    QTest.mouseDClick(row, button, Qt.KeyboardModifier.NoModifier, at)
    QTest.mouseRelease(row, button, Qt.KeyboardModifier.NoModifier, at)


def test_one_click_opens_and_a_double_click_plays_once(rail):
    seen = _signals(rail)
    QTest.mouseClick(rail.row("beta"), Qt.MouseButton.LeftButton)
    assert seen == [("open", "beta")]
    seen.clear()
    _double_click(rail.row("delta"))
    assert seen.count(("play", "delta")) == 1
    assert seen[0] == ("open", "delta") and seen[-1] == ("play", "delta")


def test_a_double_right_click_does_not_play(rail):
    seen = _signals(rail)
    _double_click(rail.row("beta"), Qt.MouseButton.RightButton)
    assert ("play", "beta") not in seen


def _tip(row):
    return row.toolTip().replace("\xa0", " ")


def test_the_tooltip_says_how_to_play_only_when_the_game_can_start(rail):
    ready = Status("installed", data={"installed": True})
    rail.set_status("beta", ready)
    assert "Double-click to play" in _tip(rail.row("beta"))
    assert "Double-click" not in _tip(rail.row("alpha"))
    rail.set_status("beta", Status("running", running=True))
    assert "Double-click" not in _tip(rail.row("beta"))
