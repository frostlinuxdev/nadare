# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Read the pixels of the active X11 window with plain ``ctypes`` and libX11.

Proton games are X11 windows (XWayland on a Wayland desktop) unless they run as native Wayland
windows, so this reads a game's own frame in milliseconds, with no screenshot portal (slow, and
on KDE it starts a launch-feedback animation per shot). A window that is not X11 (the desktop
says ``_NET_ACTIVE_WINDOW`` is none) or cannot be read gives ``None``; the caller falls back.

On XWayland (seen on NVIDIA with a fullscreen Proton game) a read after a pause, and sometimes
the one after it, can return an old frame, seconds old; reads a few milliseconds later return
the current one. So the window is read again until the picture
changes, and that newer frame is kept; a picture that stays the same for :data:`SETTLE_LIMIT`
is a still scene, and any of its reads is right.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import time
from dataclasses import dataclass
from typing import Any

from . import x11windows

_XA_WINDOW = 33
_ZPIXMAP = 2
_ALL_PLANES = 0xFFFFFFFF
_IS_VIEWABLE = 2

#: Smaller windows are Wine's helper windows, not a game.
MIN_SIZE = 64

#: How long to keep reading for a newer frame, and the pause between reads (seconds).
SETTLE_LIMIT = 0.2
SETTLE_STEP = 0.01


class _XImage(ctypes.Structure):
    """The leading fields of ``XImage`` (``X11/Xlib.h``)."""

    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
    ]


@dataclass(frozen=True)
class Frame:
    """32-bit pixels, little-endian ``0xffRRGGBB`` per pixel (Qt's ``Format_RGB32``)."""

    width: int
    height: int
    stride: int
    data: bytes


def _library() -> Any:
    lib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.XInternAtom.restype = ctypes.c_ulong
    lib.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
        ctypes.c_int, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p),
    ]  # fmt: skip
    lib.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
    lib.XGetImage.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
    ]  # fmt: skip
    lib.XGetImage.restype = ctypes.c_void_p
    lib.XDestroyImage.argtypes = [ctypes.c_void_p]
    lib.XFree.argtypes = [ctypes.c_void_p]
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    return lib


def _active_window(lib: Any, display: int) -> int:
    root = lib.XDefaultRootWindow(display)
    atom = lib.XInternAtom(display, b"_NET_ACTIVE_WINDOW", 0)
    kind, fmt = ctypes.c_ulong(), ctypes.c_int()
    count, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
    status = lib.XGetWindowProperty(
        display, root, atom, 0, 1, 0, _XA_WINDOW, ctypes.byref(kind), ctypes.byref(fmt),
        ctypes.byref(count), ctypes.byref(after), ctypes.byref(data),
    )  # fmt: skip
    try:
        if status != 0 or not data.value or count.value < 1 or fmt.value != 32:
            return 0
        return int(ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[0])
    finally:
        if data.value:
            lib.XFree(data)


def _read(
    lib: Any, display: int, window: int, width: int, height: int, errors: list[int]
) -> Frame | None:
    image = lib.XGetImage(display, window, 0, 0, width, height, _ALL_PLANES, _ZPIXMAP)
    try:
        lib.XSync(display, 0)
        if not image or errors:
            return None
        ximage = ctypes.cast(image, ctypes.POINTER(_XImage)).contents
        if ximage.bits_per_pixel != 32 or ximage.byte_order != 0:  # LSBFirst only
            return None
        stride = ximage.bytes_per_line
        data = ctypes.string_at(ximage.data, stride * ximage.height)
        return Frame(ximage.width, ximage.height, stride, data)
    finally:
        if image:
            lib.XDestroyImage(image)


def capture_active_window() -> Frame | None:
    """The active X11 window's pixels, or ``None`` when there is none to read."""
    try:
        lib = _library()
    except OSError:
        return None
    errors: list[int] = []

    @x11windows._XErrorHandler
    def on_error(_display: int, _event: int) -> int:
        errors.append(1)
        return 0

    # Xlib's error handler is process-wide: share the window walk's lock.
    with x11windows._WALK_LOCK:
        display = lib.XOpenDisplay(None)
        if not display:
            return None
        previous = lib.XSetErrorHandler(ctypes.cast(on_error, ctypes.c_void_p))
        try:
            window = _active_window(lib, display)
            if not window:
                return None
            attributes = x11windows._XWindowAttributes()
            if not lib.XGetWindowAttributes(display, window, ctypes.byref(attributes)):
                return None
            width, height = attributes.width, attributes.height
            if attributes.map_state != _IS_VIEWABLE or min(width, height) < MIN_SIZE:
                return None
            first = _read(lib, display, window, width, height, errors)
            if first is None:
                return None
            deadline = time.monotonic() + SETTLE_LIMIT
            while time.monotonic() < deadline:
                time.sleep(SETTLE_STEP)
                newer = _read(lib, display, window, width, height, errors)
                if newer is None:
                    break
                if newer.data != first.data:
                    return newer
            return first
        finally:
            lib.XSetErrorHandler(previous)
            lib.XCloseDisplay(display)


__all__ = ["Frame", "capture_active_window"]
