# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Steam Deck detection and Steam Deck mode (#2046 follow-up).

On a Deck, Azur Promilia (JP), when its profile names no runner and no display, runs on the pinned
GE-Proton under native Wayland: DW-Proton turns Steam Input off on Wayland, and Unity on X11 saves a
square 800x800 window on the rotated panel. Only Azur was tested on the Deck, so only Azur gets it;
several other games default to X11 because their sign-in draws blank on Wayland. The
setting exists only on a Deck and starts on there.

Detection reads DMI (``board_vendor`` Valve, ``product_name`` Jupiter = LCD, Galileo = OLED),
which the host and the Flatpak can both read. ``SteamDeck=1`` is set only in Game Mode, so it is
a fallback for when DMI cannot be read.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .config import as_bool

DMI = Path("/sys/devices/virtual/dmi/id")
PRODUCTS = frozenset({"Jupiter", "Galileo"})
SETTING = "steam_deck_mode"

#: The games Steam Deck mode changes (tested on a Deck). Every other game keeps its defaults.
KINDS = frozenset({"azurpromilia-jp-yostar"})


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def detected(dmi: Path = DMI, environ: Mapping[str, str] | None = None) -> bool:
    """Whether this machine is a Steam Deck (LCD or OLED)."""
    vendor = _read(dmi / "board_vendor")
    product = _read(dmi / "product_name")
    if vendor is not None and product is not None:
        return vendor == "Valve" and product in PRODUCTS
    env = os.environ if environ is None else environ
    return env.get("SteamDeck", "").strip() == "1"


def in_game_mode(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this process runs inside Steam's Game Mode (gamescope session)."""
    env = os.environ if environ is None else environ
    if env.get("SteamDeck", "").strip() == "1":
        return True
    if env.get("SteamGamepadUI", "").strip() == "1":
        return True
    if env.get("GAMESCOPE_WAYLAND_DISPLAY", "").strip():
        return True
    for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
        for part in env.get(key, "").split(":"):
            token = part.strip().lower()
            if token == "gamescope" or token.startswith("gamescope-"):
                return True
    return False


def mode_on(data: Mapping[str, Any] | None, *, is_deck: bool | None = None) -> bool:
    """Whether Steam Deck mode applies: only on a Deck, on unless the player turned it off.

    ``is_deck`` overrides detection (two small sysfs reads, so it is not cached).
    """
    if not (detected() if is_deck is None else is_deck):
        return False
    return bool(as_bool((data or {}).get(SETTING), True))


def applies(
    data: Mapping[str, Any] | None, kind: str | None, *, is_deck: bool | None = None
) -> bool:
    """Deck mode is on and covers this game."""
    return kind in KINDS and mode_on(data, is_deck=is_deck)
