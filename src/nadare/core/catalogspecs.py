# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The catalog of games and how they look on disk, without the Add game wizard.

Kept free of Qt widgets so start-up checks, library scans and the wizard share
one catalog without importing the dialog module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import libraries
from .directkinds import (
    CATALOG_KINDS,
    DIRECT_WIZARD,
    LAUNCHER_WIZARD,
    NATIVE_WIZARD,
    TIER_HELP,
    direct_help,
    tier_of,
)


@dataclass(frozen=True)
class GameType:
    """One selectable backend in the wizard."""

    title: str
    kind: str
    group: str = "Games"
    install_subdir: str = ""
    #: Folder (under the prefix) that holds ``install_subdir``.
    install_root: str = "drive_c/YostarGames"
    exes: tuple[str, ...] = ()
    #: Short tag shown after the title in the list (e.g. "Experimental").
    badge: str = ""
    #: Tooltip explaining the badge.
    badge_help: str = ""
    #: Longer name for the wizard list, when the profile title should stay short.
    display: str = ""


def _legacy_game(title: str, kind: str, **kwargs: Any) -> GameType:
    tier = tier_of(kind)
    return GameType(title, kind, badge=tier, badge_help=TIER_HELP[tier], **kwargs)


_CATALOG: tuple[GameType, ...] = (
    _legacy_game("Chaos Zero Nightmare", "stove-czn"),
    _legacy_game(
        "Arknights",
        "arknights-yostar",
        install_subdir="Arknights_EN",
        exes=("Arknights.exe",),
    ),
    _legacy_game(
        "Stella Sora",
        "stellasora-yostar",
        install_subdir="StellaSora_EN",
        exes=("StellaSora.exe",),
    ),
    _legacy_game(
        "Heaven Burns Red",
        "hbr-yostar",
        install_subdir="HeavenBurnsRed_EN",
        exes=("HeavenBurnsRed.exe",),
    ),
    _legacy_game(
        "Azur Promilia (JP)",
        "azurpromilia-jp-yostar",
        install_subdir="AZUPRO_JP",
        exes=("AzurPromiliaJP.exe",),
    ),
    *(
        GameType(
            title,
            kind,
            install_subdir=subdir,
            install_root=root,
            exes=(exe,),
            badge=tier_of(kind),
            badge_help=f"{direct_help(kind)} {TIER_HELP[tier_of(kind)]}",
        )
        for kind, title, root, subdir, exe in DIRECT_WIZARD
    ),
    *(
        GameType(
            title,
            kind,
            install_subdir=subdir,
            install_root=root,
            exes=(exe,),
            badge=tier_of(kind),
            badge_help=(
                "Runs the publisher's own launcher under Wine/Proton. "
                + TIER_HELP[tier_of(kind)]
                + " Anti-cheat or launcher updates can break it."
            ),
        )
        for kind, title, root, subdir, exe in LAUNCHER_WIZARD
    ),
    *(
        GameType(
            title,
            kind,
            install_subdir=subdir,
            install_root=root,
            exes=(exe,),
            badge=tier_of(kind),
            badge_help=(
                "The game's official Linux build, downloaded from the publisher. "
                + TIER_HELP[tier_of(kind)]
                + " It updates itself."
            ),
        )
        for kind, title, root, subdir, exe in NATIVE_WIZARD
    ),
)


def _catalog() -> tuple[GameType, ...]:
    """Return the full wizard catalog before availability filtering."""
    return _CATALOG


CATALOG = _catalog()


#: Kinds that run through a Wine/Proton prefix (so the wizard offers a prefix).
PREFIX_KINDS = frozenset(
    {
        "arknights-yostar",
        "stellasora-yostar",
        "hbr-yostar",
        "azurpromilia-jp-yostar",
        "stove-czn",
        *CATALOG_KINDS,
    }
)

#: Prefix kinds whose whole install lives inside the Wine prefix (no separate
#: game folder), so a picked "install folder" is really the prefix.
PREFIX_ONLY_KINDS = frozenset({"stove-czn"})


def game_spec(game: GameType) -> libraries.GameSpec:
    """How ``game`` looks on disk, for finding it in a library."""
    return libraries.GameSpec(
        kind=game.kind,
        title=game.title,
        exes=game.exes,
        install_root=game.install_root,
        install_subdir=game.install_subdir,
    )


def game_specs() -> list[libraries.GameSpec]:
    """Every catalog game, for Find games."""
    return [game_spec(game) for game in CATALOG]


__all__ = [
    "CATALOG",
    "PREFIX_KINDS",
    "PREFIX_ONLY_KINDS",
    "GameType",
    "_catalog",
    "game_spec",
    "game_specs",
]
