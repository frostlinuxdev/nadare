# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game's square icon, for the rail and the Downloads page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QPainter, QPainterPath, QPixmap

from ..core import storeicons
from .posters import backdrop


def icon_candidates(profile: dict[str, Any]) -> list[str]:
    """The game's icon files, best first: a chosen icon, the publisher's, then its logo.

    Key art is never cut into an icon; without one of these the tile shows two letters.
    """
    candidates: list[str] = []
    for value in (profile.get("icon"), storeicons.cached(profile), profile.get("logo")):
        if not value:
            continue
        # A FIFO or other non-regular file would make the decoder block while it reads.
        try:
            path = Path(str(value)).expanduser()
            if path.is_file():
                candidates.append(str(path))
        except (TypeError, ValueError, RuntimeError, OSError):
            pass  # includes RuntimeError from an unresolvable ``~user``
    return candidates


def fit_wide(art: QPixmap | None, size: int) -> QPixmap | None:
    """Keep both ends of a wide logo in a square tile of ``size`` pixels (#2470)."""
    if art is None or art.width() <= art.height():
        return art
    fitted = art.scaledToWidth(size, Qt.TransformationMode.SmoothTransformation)
    square = QPixmap(size, size)
    square.fill(Qt.GlobalColor.transparent)
    painter = QPainter(square)
    painter.drawPixmap(0, (size - fitted.height()) // 2, fitted)
    painter.end()
    return square


def tile_code(title: str) -> str:
    """Two letters for a game without an icon: its first two words, or its first two letters."""
    words = ["".join(c for c in word if c.isalnum()) for word in str(title).split()]
    words = [word for word in words if word]
    if not words:
        return "?"
    code = words[0][0] + words[1][0] if len(words) > 1 else words[0][:2]
    return code[0].upper() + (code[1:].upper() if len(words) > 1 else code[1:].lower())


def letter_tile(title: str, size: int, radius: int) -> QPixmap:
    """A tile in the game's own colour with two letters, until its icon is there."""
    tile = QPixmap(size, size)
    tile.fill(Qt.GlobalColor.transparent)
    painter = QPainter(tile)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(QRectF(tile.rect()), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, backdrop(size, size, str(title)))
    font = QFont("Inter")
    font.setPixelSize(round(size * 0.375))
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#f2f5fa"))
    painter.drawText(tile.rect(), int(Qt.AlignmentFlag.AlignCenter), tile_code(title))
    painter.end()
    return tile
