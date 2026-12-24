# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Qt's image reader and writer behind :class:`nadare.core.imagecodec.ImageCodec`.

One gate covers every Qt image call made off the GUI thread (#1062). At exit :meth:`close`
waits for the call in progress and refuses new ones, so no thread is inside Qt while Python
finalises: a WebP encode into a QBuffer that finalisation collected crashed the AppImage on
exit (exit 139, reproduced under host load).
"""

from __future__ import annotations

import array
import contextlib
import threading
from collections.abc import Iterator
from pathlib import Path

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PyQt6.QtGui import QColor, QImage, QImageReader, QLinearGradient, QPainter

from ..core.imagecodec import Closed


def _encode(image: QImage, fmt: str, quality: int = -1) -> bytes | None:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, fmt, quality):
        return None
    buffer.close()
    return bytes(data)


class QtImageCodec:
    def __init__(self) -> None:
        self._gate_lock = threading.Lock()
        self.closed = False

    @contextlib.contextmanager
    def gate(self) -> Iterator[None]:
        with self._gate_lock:
            if self.closed:
                raise Closed("Qt image work is closed for exit")
            yield

    def close(self, timeout: float = 5.0) -> bool:
        got = self._gate_lock.acquire(timeout=max(0.0, timeout))
        self.closed = True
        if got:
            self._gate_lock.release()
        return got

    def is_image(self, data: bytes) -> bool:
        with self.gate():
            return not QImage.fromData(data).isNull()

    def to_webp(self, data: bytes, quality: int) -> bytes | None:
        with self.gate():
            image = QImage.fromData(data)
            if image.isNull():
                return None
            return _encode(image, "WEBP", quality)

    def to_png(self, data: bytes) -> bytes | None:
        with self.gate():
            image = QImage.fromData(data)
            if image.isNull():
                return None
            return _encode(image, "PNG")

    def square_png(self, source: Path, size: int) -> bytes | None:
        with self.gate():
            scaled = _square(source, size)
            return None if scaled is None else _encode(scaled, "PNG")

    def size(self, source: Path) -> tuple[int, int] | None:
        with self.gate():
            found = QImageReader(str(source)).size()
            return (found.width(), found.height()) if found.isValid() else None

    def argb_square(self, source: Path, size: int) -> list[int] | None:
        with self.gate():
            scaled = _square(source, size)
            if scaled is None:
                return None
            # Format_ARGB32 keeps each pixel as one native 0xAARRGGBB number and a 32-bit
            # row needs no padding, so the bytes are the pixels row by row (#2578).
            argb = scaled.convertToFormat(QImage.Format.Format_ARGB32)
            bits = argb.constBits()
            if bits is None:
                return None
            bits.setsize(argb.sizeInBytes())
            pixels = array.array("I", bytes(bits))
            return pixels.tolist()[: size * size]

    def logo_card(self, data: bytes, top: str, bottom: str) -> bytes | None:
        with self.gate():
            logo = QImage.fromData(data)
            if logo.isNull():
                return None
            width, height = 600, 900
            logo = logo.scaled(
                width * 84 // 100,
                height * 84 // 100,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            card = QImage(width, height, QImage.Format.Format_RGB32)
            shade = QLinearGradient(0, 0, 0, height)
            shade.setColorAt(0, QColor(top))
            shade.setColorAt(1, QColor(bottom))
            painter = QPainter(card)
            painter.fillRect(card.rect(), shade)
            painter.drawImage((width - logo.width()) // 2, (height - logo.height()) // 2, logo)
            painter.end()
            return _encode(card, "PNG")


def _square(source: Path, size: int) -> QImage | None:
    """The centre square of the image at ``source`` scaled to ``size``, or ``None``."""
    image = QImage(str(source))
    if image.isNull():
        return None
    side = min(image.width(), image.height())
    square = image.copy((image.width() - side) // 2, (image.height() - side) // 2, side, side)
    return square.scaled(
        size,
        size,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
