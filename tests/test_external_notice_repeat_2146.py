# SPDX-License-Identifier: GPL-3.0-or-later
"""An external tool's full notice shows the first time per game and tool, then a short confirm
with the full text behind Show details (#2146)."""

from __future__ import annotations

import dataclasses
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt6.QtWidgets import QApplication, QMessageBox, QTextEdit
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import externalpatch
from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui import main_window
from nadare.gui.main_window import MainWindow

CPDD = externalpatch.CPDD_EN
TORI = externalpatch.TORIKUSHIII_EN
AZUR = {"backend": "azurpromilia-jp-yostar"}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class Box(QMessageBox):
    """A real message box that answers by itself and remembers what it showed."""

    answer = "accept"
    show_details = False
    shown: list[dict] = []

    def exec(self):
        seen = {"text": self.text(), "detailed": self.detailedText(), "details_shown": ""}
        if type(self).show_details:
            self.show()
            details = next(
                b for b in self.buttons() if self.buttonRole(b) == QMessageBox.ButtonRole.ActionRole
            )
            details.click()
            edit = self.findChild(QTextEdit)
            seen["details_shown"] = edit.toPlainText() if edit and edit.isVisible() else ""
        type(self).shown.append(seen)
        wanted = (
            QMessageBox.ButtonRole.AcceptRole
            if type(self).answer == "accept"
            else QMessageBox.ButtonRole.RejectRole
        )
        next(b for b in self.buttons() if self.buttonRole(b) == wanted).click()
        return 0


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    config = Config.load(tmp_path / "config.json")
    for name in ("azur", "azur2"):
        root = tmp_path / name
        root.mkdir()
        config.profiles[name] = {**AZUR, "install_dir": str(root)}
    win = MainWindow(config)
    win._current_profile = "azur"
    win.game.set_profile("azur", config.profiles["azur"])
    win.game.set_status(Status(state="installed"))
    Box.answer, Box.show_details, Box.shown = "accept", False, []
    monkeypatch.setattr(main_window, "QMessageBox", Box)
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _full(seen, tool):
    return tool.notice in seen["text"]


def test_the_first_open_shows_the_full_notice_and_the_second_a_short_confirm(window):
    assert window._confirm_external(CPDD, "In CPDD's window, choose English.") is True
    assert _full(Box.shown[-1], CPDD)

    assert window._confirm_external(CPDD, "In CPDD's window, choose English.") is True
    short = Box.shown[-1]
    assert not _full(short, CPDD)
    assert CPDD.short in short["text"]
    assert "choose English" in short["text"]  # the step is still named
    assert CPDD.notice in short["detailed"]


def test_show_details_reveals_the_full_text(window):
    window._confirm_external(CPDD)
    Box.show_details = True
    window._confirm_external(CPDD)
    assert CPDD.notice in Box.shown[-1]["details_shown"]


def test_a_changed_tool_shows_the_full_notice_again(window):
    window._confirm_external(CPDD)
    changed = dataclasses.replace(CPDD, notice=CPDD.notice + "\n\nA new risk.")
    window._confirm_external(changed)
    assert _full(Box.shown[-1], changed)
    window._confirm_external(TORI)
    assert _full(Box.shown[-1], TORI)


def test_another_game_shows_the_full_notice(window):
    window._confirm_external(CPDD)
    window._current_profile = "azur2"
    window._confirm_external(CPDD)
    assert _full(Box.shown[-1], CPDD)


def test_cancel_on_the_short_form_returns_false(window):
    window._confirm_external(CPDD)
    Box.answer = "cancel"
    assert window._confirm_external(CPDD) is False
    assert not _full(Box.shown[-1], CPDD)


def test_cancel_on_the_full_notice_stores_nothing(window):
    Box.answer = "cancel"
    assert window._confirm_external(CPDD) is False
    assert "external_notice_ack" not in window.config.profiles["azur"]
    Box.answer = "accept"
    window._confirm_external(CPDD)
    assert _full(Box.shown[-1], CPDD)


def test_the_acknowledgement_is_saved_in_the_games_profile(window, tmp_path):
    window._confirm_external(CPDD)
    again = Config.load(tmp_path / "config.json")
    assert externalpatch.notice_seen(again.profiles["azur"], CPDD)
    assert not externalpatch.notice_seen(again.profiles["azur2"], CPDD)


def test_a_changed_tool_replaces_its_old_acknowledgement():
    data: dict = {}
    data["external_notice_ack"] = externalpatch.acknowledge_notice(data, CPDD)
    changed = dataclasses.replace(CPDD, notice="other")
    data["external_notice_ack"] = externalpatch.acknowledge_notice(data, changed)
    data["external_notice_ack"] = externalpatch.acknowledge_notice(data, TORI)
    assert len(data["external_notice_ack"]) == 2
    assert externalpatch.notice_seen(data, changed) and not externalpatch.notice_seen(data, CPDD)


def test_a_hand_edited_acknowledgement_of_the_wrong_type_counts_as_unseen():
    assert not externalpatch.notice_seen({"external_notice_ack": "cpdd-en"}, CPDD)
    assert not externalpatch.notice_seen({"external_notice_ack": [3, None]}, CPDD)
