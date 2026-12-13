# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Qt's image reader and writer behind :class:`nadare.core.imagecodec.ImageCodec`.

One gate covers every Qt image call made off the GUI thread (#1062). At exit :meth:`close`
waits for the call in progress and refuses new ones, so no thread is inside Qt while Python
finalises: a WebP encode into a QBuffer that finalisation collected crashed the AppImage on
exit (exit 139, reproduced under host load).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from pathlib import Path

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PyQt6.QtGui import QImage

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
            image = QImage(str(source))
            if image.isNull():
                return None
            side = min(image.width(), image.height())
            square = image.copy(
                (image.width() - side) // 2, (image.height() - side) // 2, side, side
            )
            scaled = square.scaled(
                size,
                size,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            return _encode(scaled, "PNG")
