# SPDX-License-Identifier: GPL-3.0-or-later
"""One button per action on the game page while an update is offered (#1907).

With an update available the primary already says UPDATE, and the row under it used to
show a second "Update" that did the same thing, while nothing on the page could start the
installed version. A wrong or failing update check (Strinova, #1905) then locked the game.
The menu action now offers "Play without updating" in that state, and stays "Update"
otherwise.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.gui.game_view import GameView


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def page(qapp):
    view = GameView()
    view.set_profile("wuwa", {"backend": "direct-wuwa", "title": "Wuthering Waves"})
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.emitted = emitted
    yield view
    view.deleteLater()


def _installed(update: bool) -> Status:
    return Status(state="installed", data={"update_available": update})


def test_with_an_update_the_menu_offers_to_play_the_installed_version(page):
    page.set_status(_installed(True))
    assert page.primary.text() == "UPDATE"
    assert page.update_btn.text() == "Play without updating"
    assert page.update_btn.isEnabled()
    assert page.update_btn.toolTip()


def test_play_without_updating_launches_and_the_primary_still_updates(page):
    page.set_status(_installed(True))
    page.update_btn.trigger()
    page.primary.click()
    assert page.emitted == ["launch", "update"]


def test_there_is_only_one_update_button_with_an_update(page):
    page.set_status(_installed(True))
    labels = [page.primary.text().casefold(), page.update_btn.text().casefold()]
    assert labels.count("update") == 1


def test_without_an_update_the_menu_button_updates(page):
    page.set_status(_installed(False))
    assert page.primary.text() == "LAUNCH"
    assert page.update_btn.text() == "Update"
    page.update_btn.trigger()
    assert page.emitted == ["update"]


def test_the_menu_button_follows_the_status_both_ways(page):
    page.set_status(_installed(True))
    page.set_status(_installed(False))
    assert page.update_btn.text() == "Update"
    page.set_status(_installed(True))
    assert page.update_btn.text() == "Play without updating"


def test_play_without_updating_waits_while_the_game_runs_or_a_download_is_paused(page):
    page.set_status(Status(state="running", data={"update_available": True}))
    assert not page.update_btn.isEnabled()
    page.set_status(_installed(True))
    page.set_busy("update")
    assert not page.update_btn.isEnabled()
