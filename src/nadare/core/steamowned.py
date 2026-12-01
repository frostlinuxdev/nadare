# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Whether a game folder is one Steam installed and manages (#1943).

Steam keeps each game it installed in ``<library>/steamapps/common/<installdir>`` and writes an
``appmanifest_<appid>.acf`` beside ``common`` naming that ``installdir``. Nadare may start such
a game, but must never patch, repair or delete its files: Steam would see the change and
download the game again, or lose track of it. A folder under ``steamapps/common`` that no
manifest names (a leftover, or one Nadare installed into a Steam library itself) is not Steam's.
"""

from __future__ import annotations

import re
from pathlib import Path

_INSTALLDIR = re.compile(r'"installdir"\s+"([^"]*)"', re.IGNORECASE)

#: Why Nadare leaves a folder alone; the page and the refusals show it.
MESSAGE = "Steam manages this game's files: update or repair it in Steam"


def _manifest_dirs(steamapps: Path) -> set[str]:
    """The ``installdir`` of every app manifest in ``steamapps``, lower-cased."""
    names: set[str] = set()
    try:
        manifests = list(steamapps.glob("appmanifest_*.acf"))
    except OSError:
        return names
    for acf in manifests:
        try:
            text = acf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        names.update(m.group(1).casefold() for m in _INSTALLDIR.finditer(text))
    return names


def steam_folder(path: Path | str) -> Path | None:
    """The Steam-managed game folder ``path`` is (or lies in), or None."""
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    for folder in (resolved, *resolved.parents):
        common = folder.parent
        if common.name.casefold() != "common" or common.parent.name.casefold() != "steamapps":
            continue
        if folder.name.casefold() in _manifest_dirs(common.parent):
            return folder
        return None
    return None
