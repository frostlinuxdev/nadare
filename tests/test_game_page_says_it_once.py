# SPDX-License-Identifier: GPL-3.0-or-later
"""The game page says each thing once: running, not installed, and which build it is."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtGui import QFontMetrics
    from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QWidget
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable", allow_module_level=True)

from nadare.core.backends import Event, Status
from nadare.core.directkinds import DIRECT_WIZARD
from nadare.gui.controls import FlatCombo
from nadare.gui.game_view import GameView
from nadare.gui.theme import apply_theme


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    return app


@pytest.fixture
def page(qapp):
    view = GameView()
    view.resize(1280, 800)
    view.show()
    view.set_profile("pgr", {"backend": "direct-pgr", "title": "Punishing: Gray Raven"})
    view.set_status(Status("installed", version="4.7.0"))
    yield view
    view.close()
    view.deleteLater()
    qapp.processEvents()


def shown_texts(view) -> list[str]:
    return [
        label.text()
        for label in view.findChildren(QLabel)
        if label.isVisibleTo(view) and label.text()
    ]


def test_a_running_game_is_called_playing_by_its_button_alone(page, qapp):
    page.set_busy("launch")
    page.append_event(Event("step", "launching PGR.exe"))
    page.append_event(Event("game_running"))
    page.set_status(Status("running", running=True))
    qapp.processEvents()
    assert page.primary.text() == "PLAYING"
    assert not [text for text in shown_texts(page) if "playing" in text.casefold()]
    assert not [text for text in shown_texts(page) if "PGR.exe" in text]


def test_a_launch_step_is_shown_in_one_place(page, qapp):
    page.set_busy("launch")
    page.append_event(Event("step", "launching PGR.exe"))
    qapp.processEvents()
    assert [t.replace("\u200b", "") for t in shown_texts(page)].count("launching PGR.exe") == 1


def test_not_installed_is_said_once(page):
    page.set_status(
        Status("not_installed", message="Punishing: Gray Raven is not installed yet")
    )
    assert page.badge.isVisibleTo(page)
    assert not page.detail_label.isVisibleTo(page)


def test_a_hint_stays_when_the_repeat_goes(page):
    page.set_status(
        Status("not_installed", message="Punishing: Gray Raven is not installed yet")
    )
    page.set_found_copy("/games/pgr")
    assert page.detail_label.isVisibleTo(page)
    assert "/games/pgr" in page.detail_label.text()
    assert "not installed yet" not in page.detail_label.text()


def test_an_empty_fact_leaves_no_dot(page, qapp):
    page.set_status(Status("not_installed"))
    qapp.processEvents()
    facts = [
        page.meta_row.itemAt(i).widget()
        for i in range(page.meta_row.count())
        if page.meta_row.itemAt(i).widget().isVisibleTo(page)
    ]
    assert all(fact.text() for fact in facts)
    assert len(page.meta_row.gaps) == len(facts) - 1


CATALOG = {kind: title for kind, title, *_ in DIRECT_WIZARD}


@pytest.mark.parametrize(
    ("kind", "title", "build"),
    [
        ("direct-gfl2", "Girls' Frontline 2: Exilium", "Darkwinter"),
        ("direct-gfl2-haoplay", "Girls' Frontline 2", "Haoplay"),
    ],
)
def test_the_build_is_a_fact_and_not_part_of_the_title(page, kind, title, build):
    page.set_profile("gfl2", {"backend": kind, "title": CATALOG[kind]})
    assert page.title.text() == title
    assert page.build_label.text() == build
    assert page.build_label.isVisibleTo(page)


def test_a_name_the_player_chose_stays(page):
    page.set_profile("gfl2", {"backend": "direct-gfl2-haoplay", "title": "My GFL2"})
    assert page.title.text() == "My GFL2"
    assert page.build_label.text() == "Haoplay"
    page.set_profile("pgr", {"backend": "direct-pgr", "title": "Punishing: Gray Raven"})
    assert not page.build_label.isVisibleTo(page)


def test_the_open_list_has_room_for_its_longest_choice(qapp):
    window = QWidget()
    window.resize(900, 400)
    row = QHBoxLayout(window)
    combo = FlatCombo()
    row.addWidget(combo)
    combo.addItems(["DirectX 11 (recommended)", "DirectX 12 (beta)"])
    combo.setCurrentIndex(1)
    window.show()
    qapp.processEvents()
    combo.showPopup()
    qapp.processEvents()
    try:
        view = combo.view()
        # The rows are drawn in the combo's font, not the view's.
        longest = QFontMetrics(combo.font()).horizontalAdvance("DirectX 11 (recommended)")
        assert view.viewport().width() >= longest + 40
    finally:
        combo.hidePopup()
        window.close()
        window.deleteLater()
        qapp.processEvents()
