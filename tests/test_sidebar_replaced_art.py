# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A sidebar icon follows an icon file that is replaced under the same name."""

from __future__ import annotations

import os
from pathlib import Path

from PyQt6.QtGui import QColor, QImage

from nadare.gui.sidebar import SidebarGames


def _cover(path: Path, colour: str, stamp: int) -> None:
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(QColor(colour))
    assert image.save(str(path))
    os.utime(path, ns=(stamp, stamp))


def _colour(sidebar: SidebarGames) -> str:
    image = sidebar.row("game").icon.pixmap().toImage()
    return image.pixelColor(image.width() // 2, image.height() // 2).name()


def test_replaced_cover_is_shown(qtbot, tmp_path):
    cover = tmp_path / "game-icon.png"
    _cover(cover, "#ff0000", 1_000_000_000)
    profiles = {"game": {"title": "Game", "backend": "wine", "icon": str(cover)}}
    sidebar = SidebarGames()
    qtbot.addWidget(sidebar)
    sidebar.set_profiles(profiles)
    qtbot.waitUntil(lambda: _colour(sidebar) == "#ff0000", timeout=5000)

    _cover(cover, "#0000ff", 2_000_000_000)
    sidebar.set_profiles(profiles)
    qtbot.waitUntil(lambda: _colour(sidebar) == "#0000ff", timeout=5000)


def test_unchanged_cover_is_not_read_again(qtbot, tmp_path, monkeypatch):
    cover = tmp_path / "game-icon.png"
    _cover(cover, "#ff0000", 1_000_000_000)
    profiles = {"game": {"title": "Game", "backend": "wine", "icon": str(cover)}}
    sidebar = SidebarGames()
    qtbot.addWidget(sidebar)
    sidebar.set_profiles(profiles)
    qtbot.waitUntil(lambda: _colour(sidebar) == "#ff0000", timeout=5000)

    asked: list[str] = []
    monkeypatch.setattr(sidebar, "_request_icon", lambda name, *a: asked.append(name))
    sidebar.set_profiles(profiles)
    assert asked == []
