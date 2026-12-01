# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2065: while CPDD (or torikushiii) runs, the Azur Promilia page must not look like an update.

Seen in b29-rc6: with DNA updating and CPDD open, Azur Promilia's page showed what read as DNA's
update: an UPDATING pill, a bar stuck at 0% and the elapsed clock. The bar was the page's own
(a third-party tool reports no progress), so it gets the busy animation, the pill names what
is happening, and another game's progress still never reaches this page.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.core.events import Event
from nadare.gui.game_view import GameView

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


@pytest.mark.parametrize(
    ("op", "pill"),
    [("run_external_tool", "TRANSLATING"), ("restore_external_tool", "RESTORING")],
)
def test_external_tool_pill_names_the_work_not_an_update(view, op, pill):
    view.set_busy(op)
    assert view.badge.text() == pill
    assert "UPDATING" not in view.badge.text()


@pytest.mark.parametrize("op", ["run_external_tool", "restore_external_tool"])
def test_external_tool_bar_is_the_busy_animation_not_a_dead_zero(view, op):
    view.set_busy(op)
    assert not view.progress.isHidden()
    assert (view.progress.minimum(), view.progress.maximum()) == (0, 0)


def test_external_tool_bar_still_shows_real_progress_if_a_tool_reports_it(view):
    view.set_busy("run_external_tool")
    view.append_event(Event("progress", "Patching", 0.4))
    assert (view.progress.minimum(), view.progress.maximum()) == (0, 100)
    assert view.progress.value() == 40


def test_external_tool_bar_returns_to_idle_when_it_ends(view):
    view.set_busy("run_external_tool")
    view.finish("run_external_tool", 0)
    assert view.progress.isHidden()
    assert view.progress.maximum() == 100


def test_update_keeps_its_own_pill_and_percent_bar(view):
    view.set_busy("update")
    assert view.badge.text() == "UPDATING"
    assert view.progress.maximum() == 100


def test_another_games_update_never_reaches_the_open_page(qapp, tmp_path, monkeypatch):
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.add_profile("azur", backend="azurpromilia-jp-yostar", title="Azur Promilia")
    config.add_profile("dna", backend="direct-dna", title="DNA")
    win = MainWindow(config)
    win.controller.start = lambda profile, op, payload=None: True
    try:
        win.open_game("azur")
        win._busy["azur"] = "run_external_tool"
        win.game.set_busy("run_external_tool")
        win._busy["dna"] = "update"
        win._on_event("dna", Event("step", "Downloading update", 0.3))
        win._on_event("dna", Event("progress", "Downloading 1.2 GB", 0.55))
        assert (win.game.progress.minimum(), win.game.progress.maximum()) == (0, 0)
        assert "Downloading" not in win.game.step_label.text()
        assert win.game.badge.text() == "TRANSLATING"
    finally:
        win.close()
        win.deleteLater()


@pytest.mark.parametrize(
    ("state", "label"), [("translating", "TRANSLATING"), ("restoring", "RESTORING")]
)
def test_the_new_pills_are_ordinary_work_not_a_warning(state, label):
    from nadare.gui.theme import badge_style

    assert badge_style(state) == ("info", label)
