# SPDX-License-Identifier: GPL-3.0-or-later
"""Write a window's ``_NET_WM_ICON`` with plain ``ctypes`` and libX11 (#2578).

``_NET_WM_ICON`` (EWMH) is a list of images, each its width, its height and then
``width * height`` ARGB pixels, as 32-bit ``CARDINAL`` values. Taskbars pick the size they
need from it.

Same rules as :mod:`nadare.core.x11windows`: the same X11 socket the window list uses, no
new permission; X errors (a window that closed meanwhile) are ignored; ``None`` when libX11
or a display is missing (native Wayland).
"""

from __future__ import annotations

import ctypes
import ctypes.util
from collections.abc import Callable, Iterable
from typing import Any

from . import x11windows

#: ``XA_CARDINAL`` from ``Xatom.h``: the type EWMH gives ``_NET_WM_ICON``.
_XA_CARDINAL = 6
#: ``PropModeReplace`` from ``X.h``.
_PROP_MODE_REPLACE = 0


def _load() -> Any | None:
    """libX11 with the prototypes the icon calls need, or ``None``."""
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        x11windows._configure(lib)
        lib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.XChangeProperty.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return lib


def _with_display[T](work: Callable[[Any, int, int], T]) -> T | None:
    """Run ``work(lib, display, icon_atom)`` on a fresh connection, or ``None``.

    The window walk's lock is held: ``XSetErrorHandler`` is process-wide, so a walk running
    at the same time could put back the default handler (which exits on ``BadWindow``).
    """
    lib = _load()
    if lib is None:
        return None
    with x11windows._WALK_LOCK:
        display = lib.XOpenDisplay(None)
        if not display:
            return None
        previous = lib.XSetErrorHandler(ctypes.cast(x11windows._ignore_error, ctypes.c_void_p))
        try:
            return work(lib, display, lib.XInternAtom(display, b"_NET_WM_ICON", 0))
        finally:
            lib.XSetErrorHandler(previous)
            lib.XCloseDisplay(display)


def set_icon(windows: Iterable[int], data: list[int]) -> list[int] | None:
    """Replace each window's ``_NET_WM_ICON`` with ``data``; the windows written to.

    ``data`` is the property's values (see the module text). ``None`` when X11 cannot be
    reached.
    """
    ids = list(windows)
    values = (ctypes.c_ulong * len(data))(*(v & 0xFFFFFFFF for v in data))

    def write(lib: Any, display: int, atom: int) -> list[int]:
        for window in ids:
            lib.XChangeProperty(
                display,
                window,
                atom,
                _XA_CARDINAL,
                32,
                _PROP_MODE_REPLACE,
                ctypes.cast(values, ctypes.c_void_p),
                len(data),
            )
        lib.XFlush(display)
        return ids

    return _with_display(write)
