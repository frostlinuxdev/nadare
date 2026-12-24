# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The image work core asks for (cover checks, WebP recode, shortcut icons), without Qt.

Core does not import PyQt6 (#2322 architecture 8). The Qt implementation lives in
:mod:`nadare.qtbridge.images` and is registered by :func:`nadare.qtbridge.install`, which
:func:`nadare.app.run_cli` and :func:`nadare.gui.run` call (#2449). With no codec registered, or
once it is closed for exit (#1062), images are recognised by their signature, nothing is
recoded and no shortcut icon is made. A codec that raises never breaks the caller.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)


class Closed(RuntimeError):
    """Nadare is exiting; the codec takes no more work (#1062)."""


class ImageCodec(Protocol):
    closed: bool

    def is_image(self, data: bytes) -> bool: ...

    def to_webp(self, data: bytes, quality: int) -> bytes | None: ...

    def square_png(self, source: Path, size: int) -> bytes | None: ...

    def to_png(self, data: bytes) -> bytes | None: ...

    def argb_square(self, source: Path, size: int) -> list[int] | None: ...

    def logo_card(self, data: bytes, top: str, bottom: str) -> bytes | None: ...

    def size(self, source: Path) -> tuple[int, int] | None: ...

    def close(self, timeout: float) -> bool: ...


_codec: ImageCodec | None = None
_register_lock = threading.Lock()


def register(codec: ImageCodec) -> None:
    """Use ``codec`` for image work from now on."""
    global _codec
    with _register_lock:
        _codec = codec


def current() -> ImageCodec | None:
    return _codec


def closed() -> bool:
    """``True`` once the registered codec was closed for exit."""
    codec = _codec
    return codec is not None and bool(codec.closed)


def close(timeout: float = 5.0) -> bool:
    """Close the codec for exit; ``True`` when no call was still running after ``timeout``."""
    codec = _codec
    if codec is None:
        return True
    return codec.close(timeout)


def looks_like_image(content: bytes) -> bool:
    head = content[:12]
    return head.startswith(
        (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")
    ) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def is_image(content: bytes) -> bool:
    """True when ``content`` decodes as an image (its signature when there is no codec)."""
    codec = _codec
    if codec is None or codec.closed:
        return looks_like_image(content)
    try:
        return bool(codec.is_image(content))
    except Closed:
        return looks_like_image(content)
    except Exception:  # noqa: BLE001 - a body the codec chokes on is not an image
        return False


def decodes(content: bytes) -> bool:
    """True only when a live codec decoded ``content``: no codec or closed is ``False``.

    For checks that must not pass on a signature alone, such as the cache migration's check
    of the WebP it is about to put in place of a cover.
    """
    codec = _codec
    if codec is None or codec.closed:
        return False
    try:
        return bool(codec.is_image(content))
    except Exception:  # noqa: BLE001 - closed for exit, or an image the codec chokes on
        return False


def to_webp(content: bytes, quality: int) -> bytes | None:
    """``content`` re-encoded as WebP, or ``None`` (no codec, closed, or it failed)."""
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.to_webp(content, quality)
    except Exception as exc:  # noqa: BLE001 - recoding is an optimisation only
        log.debug("webp recode skipped: %s", exc)
        return None


def square_png(source: Path, size: int) -> bytes | None:
    """The centre square of ``source`` scaled to ``size`` as PNG bytes, or ``None``."""
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.square_png(source, size)
    except Exception as exc:  # noqa: BLE001 - closing for exit, or an odd image
        log.debug("no square image from %s: %s", source, exc)
        return None


def to_png(content: bytes) -> bytes | None:
    """``content`` (any image the codec reads) encoded as PNG, or ``None``."""
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.to_png(content)
    except Exception as exc:  # noqa: BLE001 - closing for exit, or an odd image
        log.debug("png conversion skipped: %s", exc)
        return None


def size(source: Path) -> tuple[int, int] | None:
    """Width and height of the image at ``source`` in pixels, or ``None``."""
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.size(source)
    except Exception as exc:  # noqa: BLE001 - closing for exit, or an odd image
        log.debug("no image size from %s: %s", source, exc)
        return None


def argb_square(source: Path, size: int) -> list[int] | None:
    """The centre square of ``source`` scaled to ``size``, as ``size * size`` ARGB pixels.

    Each pixel is one ``0xAARRGGBB`` number, row by row: the layout of X11's
    ``_NET_WM_ICON`` (#2578). ``None`` without a codec, once it is closed, or on an odd image.
    """
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.argb_square(source, size)
    except Exception as exc:  # noqa: BLE001 - closing for exit, or an odd image
        log.debug("no icon pixels from %s: %s", source, exc)
        return None


def logo_card(content: bytes, top: str, bottom: str) -> bytes | None:
    """The logo ``content`` whole on an upright 2:3 card shaded ``top`` to ``bottom``, as PNG.

    ``None`` without a codec, once it is closed, or when ``content`` is no image.
    """
    codec = _codec
    if codec is None or codec.closed:
        return None
    try:
        return codec.logo_card(content, top, bottom)
    except Exception as exc:  # noqa: BLE001 - closing for exit, or an odd image
        log.debug("no logo card: %s", exc)
        return None
