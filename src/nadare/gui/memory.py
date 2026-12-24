# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hand the memory of decoded pictures back to the system as soon as they are freed."""

from __future__ import annotations

import ctypes

_M_MMAP_THRESHOLD = -3  # <malloc.h>
_LARGE = 128 * 1024  # glibc's own starting value


def return_large_blocks() -> bool:
    """Keep glibc from raising its limit for memory it maps on its own.

    By default the limit grows to the size of the largest block freed so far, up to 32 MB. After
    the first decoded background every later picture then lands in the per-thread heaps, which
    keep the space of freed ones: about 290 MB after a walk through eleven game pages. A limit
    set by hand stays fixed. It holds for this process only, not for the games it starts.
    Returns ``False`` where the C library has no such setting.
    """
    try:
        return bool(ctypes.CDLL(None).mallopt(_M_MMAP_THRESHOLD, _LARGE))
    except (AttributeError, OSError):
        return False


__all__ = ["return_large_blocks"]
