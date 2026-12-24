# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A new status moves a game's card to its place instead of building the whole grid again."""

from __future__ import annotations

import random

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication, QWidget  # noqa: E402

from nadare.core.backends import Status  # noqa: E402
from nadare.gui import library, sidebar  # noqa: E402

STATES = ("installed", "not_installed", "running", "unknown", "update_available")


def _profiles(count: int = 9) -> dict:
    return {
        f"g{i}": {"backend": "wine", "title": f"Game {chr(75 - i)}", "favourite": i in (2, 5)}
        for i in range(count)
    }


def _page(profiles, statuses=None):
    page = library.LibraryPage()
    page.resize(1000, 700)
    page.refresh(profiles)
    for name, state in (statuses or {}).items():
        page.set_state(name, Status(state))
    page.show()
    QApplication.processEvents()
    return page


def _flow_names(flow):
    return [flow.itemAt(i).widget().profile for i in range(flow.count())]


def _tab_names(page) -> list[tuple[str, str]]:
    """The grid's focusable widgets in Tab order, from the search field on."""
    grid = {}
    for name, card in page._card_widgets.items():
        grid[card] = (name, "card")
        grid[card.play_button] = (name, "play")
    out, widget = [], page.search.nextInFocusChain()
    while widget is not page.search:
        if widget in grid:
            out.append(grid[widget])
        widget = widget.nextInFocusChain()
    return out


def _shape(page):
    return {
        "order": list(page._card_widgets),
        "installed": _flow_names(page._flow),
        "rest": _flow_names(page._rest_flow),
        "title": page.grid_title.text(),
        "sections": (page.grid_section.isHidden(), page.not_installed_section.isHidden()),
        "parents": {n: c.parent() is page._container for n, c in page._card_widgets.items()},
        "hidden": [n for n, c in page._card_widgets.items() if c.isHidden()],
        "lines": {n: c._meta for n, c in page._card_widgets.items()},
        "tabs": _tab_names(page),
    }


def test_a_status_builds_no_cards(qapp, monkeypatch):
    profiles = _profiles()
    page = _page(profiles)
    built = []
    real = library.GameCard.__init__

    def init(self, *args, **kwargs):
        built.append(1)
        real(self, *args, **kwargs)

    monkeypatch.setattr(library.GameCard, "__init__", init)
    looked = []
    monkeypatch.setattr(
        library, "profile_art_candidates", lambda profile: looked.append(1) or []
    )
    for name in profiles:
        page.set_state(name, Status("installed"))
    page.set_state("g3", Status("not_installed"))
    assert built == [] and looked == []
    page.deleteLater()


@pytest.mark.parametrize("seed", range(6))
def test_moved_cards_end_up_like_a_new_grid(qapp, seed):
    rng = random.Random(seed)
    profiles = _profiles()
    page = _page(profiles)
    if seed % 2:
        page.search.setText("game")
    statuses: dict[str, str] = {}
    for _ in range(25):
        name = rng.choice(list(profiles))
        statuses.pop(name, None)
        statuses[name] = rng.choice(STATES)
        page.set_state(name, Status(statuses[name]))
        QApplication.processEvents()
    fresh = library.LibraryPage()
    fresh.resize(1000, 700)
    fresh._statuses = {name: Status(state) for name, state in statuses.items()}
    fresh.refresh(profiles)
    fresh.show()
    if seed % 2:
        fresh.search.setText("game")
    QApplication.processEvents()
    assert _shape(page) == _shape(fresh)
    # The next refresh sees nothing new, so it keeps these cards too.
    cards = dict(page._card_widgets)
    page.refresh(profiles)
    assert page._card_widgets == cards
    page.deleteLater()
    fresh.deleteLater()


def test_the_focused_card_keeps_focus_when_it_changes_section(qapp):
    page = _page(_profiles(), {"g0": "installed", "g1": "installed"})
    QApplication.setActiveWindow(page) if hasattr(QApplication, "setActiveWindow") else None
    page.activateWindow()
    page._card_widgets["g1"].setFocus()
    QApplication.processEvents()
    assert isinstance(QApplication.focusWidget(), QWidget)
    page.set_state("g1", Status("not_installed"))
    assert QApplication.focusWidget() is page._card_widgets["g1"]
    page.deleteLater()


def test_a_changed_title_still_builds_the_card_again(qapp):
    profiles = _profiles()
    page = _page(profiles, {"g0": "installed"})
    old = page._card_widgets["g4"]
    profiles["g4"]["title"] = "Another name"
    page.set_state("g1", Status("installed"))
    page.refresh(profiles)
    assert page._card_widgets["g4"] is not old
    assert page._card_widgets["g4"]._title == "Another name"
    page.deleteLater()


def _rows(games):
    layout = games._rows_layout
    shown = [layout.itemAt(i).widget() for i in range(layout.count())]
    rows = [w for w in shown if isinstance(w, sidebar.GameRow)]
    tabs, widget = [], rows[0]
    while True:
        if widget in rows:
            tabs.append(widget.profile)
        widget = widget.nextInFocusChain()
        if widget is rows[0]:
            break
    names = [row.profile for row in rows]
    looks = [
        (row.accessibleName(), row.accessibleDescription(), row.toolTip())
        for row in rows
    ]
    return names, tabs, looks, games.profiles()


@pytest.mark.parametrize("hide", [False, True])
def test_a_status_refreshes_only_its_own_sidebar_row(qapp, monkeypatch, hide):
    rng = random.Random(4)
    profiles = _profiles()
    games = sidebar.SidebarGames()
    games.set_profiles(profiles)
    games.set_hide_uninstalled(hide)
    looked = []
    real = sidebar.GameRow.update_content
    monkeypatch.setattr(
        sidebar.GameRow,
        "update_content",
        lambda self, *a: (looked.append(self.profile), real(self, *a))[1],
    )
    for _ in range(40):
        name = rng.choice(list(profiles))
        looked.clear()
        games.set_status(name, Status(rng.choice(STATES)))
        assert set(looked) <= {name}
        names, tabs, looks, listed = _rows(games)
        assert names == tabs == listed == games._ordered()
        games._rebuild()
        assert _rows(games) == (names, tabs, looks, listed)
    games.deleteLater()
