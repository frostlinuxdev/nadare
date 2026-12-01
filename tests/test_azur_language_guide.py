# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Language row links to the site's guide for switching translations."""

from __future__ import annotations

import dataclasses
import os
import re

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import externalpatch
from nadare.core.backends import Status
from nadare.gui import links
from nadare.gui.game_view import GameView

TOOLS = (externalpatch.CPDD_EN, externalpatch.TORIKUSHIII_EN)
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


def _href(label) -> list[str]:
    return re.findall(r'<a href="([^"]*)"', label.text())


def test_the_guide_is_the_sites_azur_promilia_page():
    assert externalpatch.LANGUAGE_GUIDE_URL == "https://nadare.app/azur-promilia"
    # Each tool names its game's guide, so another game's row never links to Azur's page.
    for tool in TOOLS:
        assert tool.guide_url == externalpatch.LANGUAGE_GUIDE_URL


def test_the_link_shows_with_the_language_row(view):
    view.set_external(TOOLS)
    assert not view.language_guide.isHidden()
    assert _href(view.language_guide) == [externalpatch.LANGUAGE_GUIDE_URL]
    assert view.language_guide.textFormat() == Qt.TextFormat.RichText


def test_no_tools_no_link(view):
    view.set_external(TOOLS)
    assert not view.language_guide.isHidden()
    view.set_external(())
    assert view.language_guide.isHidden()


def test_another_games_page_has_no_link(view):
    view.set_external(TOOLS)
    assert not view.language_guide.isHidden()
    view.set_profile("other", {"backend": "wuwa-global"})
    view.set_status(Status(state="installed"))
    view.set_external(())
    assert view.language_guide.isHidden()


def test_a_tool_without_a_guide_gets_no_link(view):
    bare = tuple(dataclasses.replace(tool, guide_url="") for tool in TOOLS)
    view.set_external(bare)
    assert not view.language_combo.isHidden()  # the row itself still shows
    assert view.language_guide.isHidden()


def test_not_installed_no_link(view):
    view.set_external(TOOLS)
    view.set_status(Status(state="not_installed"))
    assert view.language_guide.isHidden()


@pytest.mark.parametrize("state", ["none", "applied", "partial", "undone"])
def test_the_link_stays_whatever_is_in_the_game(view, state):
    view.set_external(TOOLS, state, active=externalpatch.CPDD_EN.id)
    assert not view.language_guide.isHidden()


def test_the_link_stays_while_updating_running_or_busy(view):
    view.set_external(TOOLS)
    view.set_status(Status(state="update_available"))
    assert not view.language_guide.isHidden()
    view.set_status(Status(state="installed", running=True))
    assert not view.language_guide.isHidden()


def test_clicking_goes_through_the_pages_opener(view, monkeypatch):
    opened = []
    monkeypatch.setattr(view, "_open_external", opened.append)
    view.set_external(TOOLS)
    view.language_guide.linkActivated.emit(externalpatch.LANGUAGE_GUIDE_URL)
    assert opened == [externalpatch.LANGUAGE_GUIDE_URL]


def test_the_real_opener_takes_only_web_links(view, monkeypatch):
    opened = []
    monkeypatch.setattr(
        links.QDesktopServices, "openUrl", lambda url: opened.append(url.toString())
    )
    view.set_external(TOOLS)
    for bad in ("file:///etc/passwd", "javascript:alert(1)", "nadare://x"):
        view.language_guide.linkActivated.emit(bad)
    assert opened == []
    view.language_guide.linkActivated.emit(externalpatch.LANGUAGE_GUIDE_URL)
    assert opened == [externalpatch.LANGUAGE_GUIDE_URL]


def test_the_label_does_not_open_links_by_itself(view):
    # Qt's own opener would bypass links.open_external's http(s)-only check.
    assert not view.language_guide.openExternalLinks()


def test_the_link_wraps_and_keeps_the_normal_cursor(view):
    # Wraps like the other lines in the column (narrow window, Steam Deck); Qt shows the hand
    # over the link text itself, so the blank space beside it keeps the arrow.
    assert view.language_guide.wordWrap()
    assert not view.language_guide.testAttribute(Qt.WidgetAttribute.WA_SetCursor)
