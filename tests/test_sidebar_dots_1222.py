# SPDX-License-Identifier: GPL-3.0-or-later
"""The sidebar's update and playing dots stay in view beside a long title."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QPoint

from nadare.core.backends import Status
from nadare.gui.sidebar import SidebarGames

TITLES = ("GODDESS OF VICTORY: NIKKE", "Punishing: Gray Raven", "osu!")


@pytest.mark.parametrize("copies", [1, 12])  # without and with a scroll bar
@pytest.mark.parametrize("width", [180, 150])
def test_every_dot_is_inside_the_list(qapp, copies: int, width: int) -> None:
    names = {f"g{i}-{n}": title for i in range(copies) for n, title in enumerate(TITLES)}
    sidebar = SidebarGames()
    sidebar.resize(width, 400)
    sidebar.set_profiles(
        {name: {"title": title, "backend": "wine"} for name, title in names.items()},
        {name: Status(state="installed", data={"update_available": True}) for name in names},
    )
    sidebar.show()
    qapp.processEvents()

    view = sidebar.scroll.viewport()
    for name in names:
        row = sidebar.row(name)
        assert row.dot.isVisible()
        right = row.dot.mapTo(view, QPoint(row.dot.width(), 0)).x()
        assert right <= view.width(), row.title_label.text()
    sidebar.deleteLater()


def test_the_title_is_whole_on_hover_and_never_markup(qapp) -> None:
    title = "<b>A very long title</b> that cannot fit beside the icon"
    sidebar = SidebarGames()
    sidebar.resize(180, 400)
    sidebar.set_profiles({"g": {"title": title, "backend": "wine"}}, {})
    sidebar.show()
    qapp.processEvents()

    row = sidebar.row("g")
    assert row.accessibleName() == title
    assert "&lt;b&gt;" in row.toolTip() and "<b>" not in row.toolTip()
    sidebar.deleteLater()
