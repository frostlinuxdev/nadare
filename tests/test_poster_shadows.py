# SPDX-License-Identifier: GPL-3.0-or-later
"""A poster's shadow fades out beside the grid; the grid's own edge does not cut it off."""

import pytest
from PyQt6.QtCore import QPoint
from PyQt6.QtWidgets import QApplication, QScrollArea, QWidget

from nadare.gui.library import LibraryPage
from nadare.gui.posters import PosterArt
from nadare.gui.shadows import CastShadows
from nadare.gui.store import StorePage
from nadare.gui.theme import scaled


def _library():
    page = LibraryPage()
    page.refresh({f"g{n}": {"title": f"Game {n}", "backend": "wine"} for n in range(12)})
    return page


@pytest.mark.parametrize("make", [StorePage, _library], ids=["store", "library"])
def test_there_is_room_for_the_shadow_on_every_side(qtbot, make):
    page = make()
    qtbot.addWidget(page)
    page.resize(1100, 700)
    page.show()
    QApplication.processEvents()
    area = page.findChild(QScrollArea)
    floors = [c.parent() for c in page.findChildren(CastShadows)]
    arts = [a for a in area.widget().findChildren(PosterArt) if a.isVisible()]
    assert arts
    for floor in floors:
        assert floor is area.widget()
    spread, drop = scaled(CastShadows.SPREAD), scaled(CastShadows.DROP)
    for art in arts:
        at = art.mapTo(area.widget(), QPoint(0, 0))
        assert at.x() >= spread
        assert at.x() + art.width() + spread <= area.widget().width()
        assert at.y() >= spread - drop


def test_a_removed_poster_leaves_no_shadow_behind(qtbot):
    painted = []

    class Floor(QWidget):
        def paintEvent(self, event):  # noqa: N802 - Qt naming
            painted.append(event.rect())

    floor = Floor()
    qtbot.addWidget(floor)
    floor.resize(300, 300)
    picture = QWidget(floor)
    picture.setGeometry(100, 100, 80, 80)
    CastShadows(floor, lambda: [picture])
    floor.show()
    qtbot.waitExposed(floor)
    QApplication.processEvents()
    painted.clear()
    picture.hide()
    qtbot.waitUntil(lambda: any(r.contains(floor.rect()) for r in painted), timeout=1000)
