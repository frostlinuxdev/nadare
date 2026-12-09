# SPDX-License-Identifier: GPL-3.0-or-later
"""b29 final review 2 (high): the "cannot be cancelled" tooltip goes when the operation ends."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core.backends import Status


@pytest.fixture
def view():
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.game_view import GameView

    app = QApplication.instance() or QApplication([])
    page = GameView()
    page.set_profile("g", {"backend": "direct-bd2", "title": "G"})
    page.set_status(Status("installed", data={"can_repair": True, "can_update": True}))
    yield page
    page.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("operation", ["run_external_tool", "restore_external_tool", "verify"])
def test_the_cannot_be_cancelled_tip_goes_when_the_operation_ends(view, operation):
    from nadare.gui.main_window_parts.operations import uncancellable_tip

    view.primary.setToolTip(uncancellable_tip(operation))  # what _on_busy sets while it runs
    view._refresh_actions()  # the operation ended: nothing is busy
    assert view.primary.toolTip() == ""


def test_a_tooltip_of_its_own_is_left_alone(view):
    view.primary.setToolTip("Something else")
    view._refresh_actions()
    assert view.primary.toolTip() == "Something else"


def test_the_tip_goes_from_play_while_another_process_is_busy(view):
    """Play stays on while another process holds the lock; it must not keep a stale tip."""
    from nadare.gui.main_window_parts.operations import uncancellable_tip

    view.primary.setToolTip(uncancellable_tip("run_external_tool"))
    view._busy_elsewhere = True
    view._refresh_actions()
    assert view._primary_op() == "launch" and view.primary.isEnabled()
    assert view.primary.toolTip() == ""


def test_a_held_install_button_says_why_after_the_clear(view):
    from nadare.gui.game_view_parts.status import BUSY_ELSEWHERE, UNCANCELLABLE

    view.set_status(Status("not_installed"))
    view.primary.setToolTip(UNCANCELLABLE)
    view._busy_elsewhere = True
    view._refresh_actions()
    assert view._primary_op() not in ("launch", "stop") and not view.primary.isEnabled()
    assert view.primary.toolTip() == BUSY_ELSEWHERE


@pytest.mark.parametrize("operation", ["launch", "remove", "install"])
def test_busy_elsewhere_is_not_carried_into_an_operation(view, operation):
    """Final review 3: Play without updating stays on while busy elsewhere; what it starts
    must not keep "Another Nadare window ..." on PLAYING (nor on REMOVING or CANCEL)."""
    from nadare.gui.game_view_parts.status import BUSY_ELSEWHERE

    view.set_status(Status("update_available", data={"can_update": True}))
    view.set_busy_elsewhere(True)
    assert view.primary.toolTip() == BUSY_ELSEWHERE  # Update is held; Play without updating is not
    view.set_busy(operation)
    assert view.primary.toolTip() == ""


def test_a_refresh_during_an_uncancellable_run_keeps_its_tip(view):
    from nadare.gui.game_view_parts.status import UNCANCELLABLE

    view.set_busy("run_external_tool")
    view.primary.setToolTip(UNCANCELLABLE)  # _on_busy sets it after set_busy
    view._refresh_actions()  # a status line arrives mid-run
    assert view.primary.toolTip() == UNCANCELLABLE


@pytest.mark.parametrize("operation", ["verify", "verify_quick", "run_external_tool"])
def test_uncancellable_operation_stays_disabled_and_not_cancel_on_refresh_2268(view, operation):
    """Uncancellable ops must not revert to an enabled CANCEL button on _refresh_actions (#2268)."""
    from nadare.gui.main_window_parts.operations import uncancellable_tip

    # A direct game's check can stop (#2281); osu!'s cannot.
    view.set_profile("g", {"backend": "native-osu", "title": "G"})
    view.set_busy(operation)
    view._refresh_actions()
    assert not view.primary.isEnabled()
    assert view.primary.text() != "CANCEL"
    assert view.primary.toolTip() == uncancellable_tip(operation)


def test_uncancellable_operation_stays_disabled_after_reopening_game_page_2268(
    tmp_path, qapp, monkeypatch
):
    """Switching away and back during an uncancellable op must not re-enable CANCEL (#2268)."""
    from nadare.core import artwork
    from nadare.core.config import Config
    from nadare.gui.game_view_parts.status import CHECK_UNCANCELLABLE
    from nadare.gui.main_window import MainWindow
    from nadare.gui.workers import BackendController

    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: None)
    monkeypatch.setattr(BackendController, "start", lambda self, *a, **k: True)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("g", backend="native-osu", title="Game")  # direct games can cancel (#2281)
    config.save()

    window = MainWindow(config)
    try:
        window.open_game("g")
        window._on_busy("g", "verify", True)
        window.show_library()
        window.open_game("g")
        assert not window.game.primary.isEnabled()
        assert window.game.primary.text() != "CANCEL"
        assert window.game.primary.toolTip() == CHECK_UNCANCELLABLE
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("operation", ["install", "update", "repair"])
def test_cancellable_operation_keeps_active_cancel_button_2268(view, operation):
    """Neighbour: cancellable operations still show an active CANCEL button (#2268)."""
    view.set_busy(operation)
    view._refresh_actions()
    assert view.primary.isEnabled()
    assert view.primary.text() == "CANCEL"


@pytest.mark.parametrize("operation", ["verify", "verify_quick"])
def test_a_direct_games_check_offers_cancel_2281(view, operation):
    """Check game files on a direct game reads files and stops on Cancel (#2281)."""
    view.set_busy(operation)  # the fixture's game is direct-bd2
    view._refresh_actions()
    assert view.primary.isEnabled()
    assert view.primary.text() == "CANCEL"
    assert view.primary.toolTip() == ""
