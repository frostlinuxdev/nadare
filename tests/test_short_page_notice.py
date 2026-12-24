# SPDX-License-Identifier: GPL-3.0-or-later
"""A game's page and Install window say what the player must do, not how Nadare installs it."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import backends as core_backends
from nadare.core.backends import Status
from nadare.gui.game_view import GameView
from nadare.gui.quick_install import QuickInstallDialog, facts_for

#: Words about Nadare's own workings, which a player has no use for.
INTERNALS = (
    "prefix", "helper", "process", "server", "cdn", "token", "7-zip", "webview", "wayland",
    "nadare", "miniloader",
)  # fmt: skip


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(qapp):
    widget = GameView()
    yield widget
    widget.deleteLater()
    qapp.processEvents()


def test_every_line_is_short_and_not_about_how_nadare_works():
    seen = 0
    for kind in core_backends.kinds():
        notice = core_backends.page_notice(kind)
        if not notice:
            continue
        seen += 1
        assert len(notice[0]) <= 90, (kind, len(notice[0]))
        assert not [word for word in INTERNALS if word in notice[0].lower()], kind
        assert notice[1].startswith("https://"), kind
    assert seen > 5


def test_the_line_shows_before_the_install_and_goes_after_it(view):
    view.set_profile("nikke", {"backend": "launcher-nikke", "title": "NIKKE"})
    view.set_status(Status("not_installed"))
    assert not view.notice_label.isHidden()
    assert view.notice_label.text() == core_backends.page_notice("launcher-nikke")[0]
    view.set_status(Status("installed"))
    assert view.notice_label.isHidden()


def test_an_interrupted_update_counts_as_installed(view):
    view.set_profile("nikke", {"backend": "launcher-nikke", "title": "NIKKE"})
    view.set_status(Status("not_installed", data={"update_interrupted": True}))
    assert view.notice_label.isHidden()


@pytest.mark.parametrize("kind", ["direct-endfield", "native-osu", "wine"])
def test_a_game_with_nothing_to_say_has_no_line(view, kind):
    view.set_profile("nikke", {"backend": "launcher-nikke", "title": "NIKKE"})
    view.set_profile("g", {"backend": kind, "title": "G"})
    view.set_status(Status("not_installed"))
    assert view.notice_label.isHidden() and view.notice_label.text() == ""


def test_the_install_window_keeps_the_site_link_without_a_line(qapp):
    dialog = QuickInstallDialog(
        "Endfield",
        notice="",
        describe=lambda chosen: ("/games", "500 GiB free", "About 60 GiB."),
        facts=facts_for("direct-endfield"),
    )
    try:
        assert dialog.page_notice_label.isHidden()
        assert not dialog.page_notice_link.isHidden()
        assert dialog.page_notice_link.text() == "Official site"
        assert dialog.delivery_label.text() == "Direct download"
    finally:
        dialog.deleteLater()
