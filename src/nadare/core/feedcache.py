# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The small on-disk cache of a feed: one JSON file per feed, for one address at a time.

An entry holds ``url``, ``payload`` and the times ``ok_at`` and ``failed_at``. It only saves
requests: a cache that cannot be read or written never stops the feed.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import atomicfile, paths

log = logging.getLogger("nadare.feedcache")


def read(name: str, url: str) -> dict[str, Any]:
    """The entry saved for ``url``, or an empty one."""
    try:
        entry = json.loads((paths.cache_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return entry if isinstance(entry, dict) and entry.get("url") == url else {}


def write(name: str, entry: dict[str, Any]) -> None:
    try:
        atomicfile.write(paths.cache_dir() / name, json.dumps(entry), make_parent=True)
    except OSError:
        log.debug("could not write the cache %s", name, exc_info=True)


def within(stamp: Any, now: float, seconds: float) -> bool:
    """Whether ``stamp`` is less than ``seconds`` old. A time in the future does not count."""
    return isinstance(stamp, (int, float)) and 0 <= now - stamp < seconds


__all__ = ["read", "within", "write"]
