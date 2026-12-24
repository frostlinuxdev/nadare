# SPDX-License-Identifier: GPL-3.0-or-later
"""Logging in or out never moves the other buttons of the game page.

The progress strip capped the width of the whole first screen in a wide window, so every button
moved 16 px when an operation started and back when it ended. The account button also sat in the
middle of the row, so the buttons after it moved when it came, went or changed its text.
"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QPoint, QRect

from nadare.core.backends import Event, Status
from nadare.gui.game_view import GameView
from nadare.gui.theme import apply_theme

# These tests restyle the whole app: end earlier tests' windows first (#1024).
pytestmark = pytest.mark.usefixtures("restyle_safe")


@pytest.fixture(params=[(1220, 800), (1540, 900), (1860, 1050)], ids=str)
def page(qapp, request):
    old = qapp.styleSheet()
    apply_theme(qapp)
    view = GameView()
    view.set_profile("mongil", {"backend": "direct-mongil", "title": "Mongil: Star Dive"})
    view.resize(*request.param)
    view.show()
    yield view
    view.close()
    view.deleteLater()
    qapp.setStyleSheet(old)


def _status(logged_in: bool) -> Status:
    data = {"logged_in": logged_in, "login_required": not logged_in}
    return Status("installed", "1.0", message="", data=data)


def _places(qapp, view: GameView) -> dict[str, QRect]:
    for _ in range(3):
        qapp.processEvents()
    buttons = {
        "primary": view.primary,
        "logs": view.logs,
        "settings": view.settings,
        "more": view.more_button,
    }
    assert all(button.isVisible() for button in buttons.values())
    return {
        name: QRect(button.mapTo(view, QPoint(0, 0)), button.size())
        for name, button in buttons.items()
    }


@pytest.mark.parametrize("operation", ["login", "logout"])
def test_the_buttons_stay_where_they_are(qapp, page, operation) -> None:
    page.set_status(_status(operation == "logout"))
    before = _places(qapp, page)

    page.set_busy(operation)
    assert _places(qapp, page) == before
    page.append_event(Event("step", "Opening the sign-in window…"))
    assert _places(qapp, page) == before
    page.finish(operation, 0)
    assert _places(qapp, page) == before
    page.set_status(_status(operation == "login"))
    assert _places(qapp, page) == before


def test_a_notice_does_not_narrow_the_page(qapp, page) -> None:
    page.set_status(_status(True))
    before = _places(qapp, page)
    page.safety_status.setText("A line about this game.")
    page.safety_status.setVisible(True)
    assert _places(qapp, page) == before


@pytest.mark.parametrize("operation", ["login", "logout"])
def test_the_step_of_a_login_is_written_once(qapp, page, operation) -> None:
    page.set_status(_status(operation == "logout"))
    page.set_busy(operation)
    page.append_event(Event("step", "Opening the sign-in window…"))
    assert page.step_label.isVisible()
    assert page.detail_label.isHidden()
