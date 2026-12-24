# SPDX-License-Identifier: GPL-3.0-or-later
"""The sidebar's app-update button shows its whole text when the sidebar has names."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6")

from PyQt6.QtCore import QRect  # noqa: E402
from PyQt6.QtGui import QFont, QFontMetrics  # noqa: E402

from nadare.gui.main_window_parts.selfupdate import SelfUpdateMixin  # noqa: E402
from nadare.gui.rail import RailButton  # noqa: E402
from nadare.gui.theme import scaled  # noqa: E402


def _fits(button: RailButton) -> bool:
    font = QFont(button.font())
    font.setPixelSize(scaled(RailButton.WIDE_LABEL))
    font.setWeight(QFont.Weight.DemiBold)
    room = QRect(button.rect()).adjusted(scaled(44), 0, -scaled(8), 0).width()
    return QFontMetrics(font).horizontalAdvance(button.name()) <= room


@pytest.mark.parametrize("version", ["0.1.0b45", "0.1.0b145", "0.10.0"])
def test_the_version_is_not_cut_off(qapp, version):
    button = RailButton("", "update", accent=True)
    button.set_wide(True)
    window = SimpleNamespace(
        update_button=button,
        game=SimpleNamespace(set_update_offer=lambda _v: None),
        config=SimpleNamespace(data={"dismissed_update": version}),
    )
    SelfUpdateMixin._show_update(
        window, SimpleNamespace(version=version, name="Nadare", url="https://example.invalid/r")
    )
    assert version in button.text()
    assert _fits(button)


def test_the_restart_text_is_not_cut_off_and_the_hover_text_follows(qapp):
    button = RailButton("", "update", accent=True)
    button.set_wide(True)
    button.setToolTip("Nadare v0.1.0b45 is available.")
    window = SimpleNamespace(
        update_button=button,
        update_banner=SimpleNamespace(show_message=lambda *_a: None),
        _update_version="0.1.0b45",
        _close_update_progress=lambda: None,
        _notice_offers_update=lambda: False,
        _offer_restart=lambda: None,
    )
    SelfUpdateMixin._on_update_installed(window, "/tmp/Nadare.AppImage")
    assert "Restart" in button.text()
    assert _fits(button)
    assert "Restart" in button.toolTip()
