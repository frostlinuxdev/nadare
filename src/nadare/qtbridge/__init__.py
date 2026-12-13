# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Qt implementations of the hooks ``nadare.core`` offers (#2322 architecture 8).

Core does not import PyQt6: images go through :mod:`nadare.core.imagecodec` and sleep/idle
inhibitors through :mod:`nadare.core.inhibit`. :func:`install` registers the Qt versions;
:func:`nadare.app.run_cli` and :func:`nadare.gui.run` call it, so the CLI and the GUI (also
the packaged one, which starts without ``run_cli``, #2449) both get them. Without PyQt6 it
does nothing and core falls back (image signatures, no recode, no icons, no inhibitor).
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

_installed = False
_lock = threading.Lock()


def install() -> None:
    """Register the Qt image codec and D-Bus inhibitors once per process."""
    global _installed
    with _lock:
        if _installed:
            return
        _installed = True
        from ..core import imagecodec, inhibit

        try:
            from . import dbus, images
        except Exception:  # noqa: BLE001 - no usable PyQt6: core falls back
            log.debug("Qt is not available; image work and inhibitors fall back", exc_info=True)
            return
        if imagecodec.current() is None:
            imagecodec.register(images.QtImageCodec())
        inhibit.register(dbus.hold_portal)
        inhibit.register(dbus.hold_login1)


__all__ = ["install"]
