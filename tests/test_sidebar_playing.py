# SPDX-License-Identifier: GPL-3.0-or-later
"""A running game says "Playing" in the sidebar, in the bright accent, without animation (#1136)."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtCore import QPropertyAnimation
    from PyQt6.QtWidgets import QApplication, QGraphicsDropShadowEffect
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.gui import theme
from nadare.gui.sidebar import ROW_HEIGHT, GameRow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _row(status):
    row = GameRow("g", "Game")
    row.set_state(status)
    return row


def _contrast(a: str, b: str) -> float:
    def luminance(colour: str) -> float:
        values = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in values]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_a_running_game_says_playing(qapp):
    row = _row(Status(state="running", running=True))
    assert row.dot.property("kind") == "running" and not row.dot.isHidden()
    assert "Playing" in row.accessibleDescription()
    assert "Playing" in row.toolTip()  # the rail has no names, so the pointer says it


@pytest.mark.parametrize(
    "status",
    [None, Status(state="installed"), Status(state="installed", data={"update_available": True})],
)
def test_other_states_do_not(qapp, status):
    row = _row(status)
    assert "Playing" not in row.accessibleDescription()
    assert "Playing" not in row.toolTip()


def test_it_goes_away_when_the_game_stops(qapp):
    row = _row(Status(state="running", running=True))
    row.set_state(Status(state="installed"))
    assert "Playing" not in row.toolTip()
    assert row.dot.isHidden()


def test_the_running_dot_is_painted_in_the_live_colour(qapp):
    # Blue-and-black palette (no green, see test_theme): the bright accent, not the update amber.
    assert theme.LIVE == theme.ACCENT_HI and theme.LIVE != theme.WARN
    assert _contrast(theme.LIVE, theme.PANEL) >= 4.5  # the sidebar background
    row = _row(Status(state="running", running=True))
    image = row.dot.grab().toImage()
    names = [
        image.pixelColor(x, image.height() // 2).name() for x in range(image.width())
    ]
    assert theme.LIVE in names and theme.WARN not in names


def test_no_glow_or_animation(qapp):
    row = _row(Status(state="running", running=True))
    assert not row.findChildren(QPropertyAnimation)
    assert not isinstance(row.dot.graphicsEffect(), QGraphicsDropShadowEffect)


def test_the_dot_stays_inside_the_row(qapp):
    row = _row(Status(state="running", running=True))
    row.resize(80, ROW_HEIGHT)
    row.show()
    qapp.processEvents()
    assert row.rect().contains(row.dot.geometry())
    row.close()
