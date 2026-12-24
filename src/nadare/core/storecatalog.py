# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Headless model for Nadare's built-in game store."""

from __future__ import annotations

from dataclasses import dataclass

from . import backends, steamstore
from .artwork import publisher_art_kinds
from .directkinds import (
    ART,
    DIRECT_LABEL,
    DIRECT_WIZARD,
    HELD_BACK_KINDS,
    HOYO_KINDS,
    LAUNCHER_LABEL,
    LAUNCHER_WIZARD,
    NATIVE_LABEL,
    NATIVE_WIZARD,
    TIER_EXPERIMENTAL,
    TIER_HELP,
    TIER_VERIFIED,
    gated_off_kinds,
    hoyo_visible,
    tier_of,
)

#: Older games use the same support tiers as the direct catalog.
_LEGACY_ROWS = (
    ("stove-czn", "Chaos Zero Nightmare"),
    ("arknights-yostar", "Arknights"),
    ("stellasora-yostar", "Stella Sora"),
    ("hbr-yostar", "Heaven Burns Red"),
    ("azurpromilia-jp-yostar", "Azur Promilia (JP)"),
)


@dataclass(frozen=True)
class StoreEntry:
    """Facts displayed for one built-in catalog game."""

    kind: str
    title: str
    tier: str
    tier_help: str
    delivery_label: str
    size_bytes: int | None
    has_art: bool
    notice: tuple[str, str] | tuple[str, str, str] | None
    installed: bool = False
    #: Name of the game when it has several builds (``""`` for a game with one).
    group: str = ""
    #: What this build is, shown in the version picker (``""`` for a game with one build).
    variant: str = ""
    available: bool = True


#: Builds of one game that the catalog lists separately: kind -> (game, what this build is).
_VARIANTS: dict[str, tuple[str, str]] = {
    "direct-gfl2": ("Girls' Frontline 2", "Exilium, Darkwinter build"),
    "direct-gfl2-haoplay": ("Girls' Frontline 2", "Haoplay global build"),
}

#: The same builds on a game's own page: its title, and the build as a fact below it.
_PAGE_NAMES: dict[str, tuple[str, str]] = {
    "direct-gfl2": ("Girls' Frontline 2: Exilium", "Darkwinter"),
    "direct-gfl2-haoplay": ("Girls' Frontline 2", "Haoplay"),
}


def page_name(kind: str, title: str) -> tuple[str, str]:
    """The title and build a game's page shows; a title the player chose is kept."""
    if kind not in _PAGE_NAMES:
        return title, ""
    name, build = _PAGE_NAMES[kind]
    catalog = next((row[1] for row in DIRECT_WIZARD if row[0] == kind), "")
    return (name if title == catalog else title), build


def _catalog_rows() -> list[tuple[str, str, str, str]]:
    """Return kind/title/delivery/tier rows from the same plain source as the wizard."""
    return [
        *(
            (kind, title, DIRECT_LABEL, tier_of(kind))
            for kind, title, *_ in DIRECT_WIZARD
        ),
        *(
            (kind, title, LAUNCHER_LABEL, tier_of(kind))
            for kind, title, *_ in LAUNCHER_WIZARD
        ),
        *(
            (kind, title, NATIVE_LABEL, tier_of(kind))
            for kind, title, *_ in NATIVE_WIZARD
        ),
        *((kind, title, DIRECT_LABEL, tier_of(kind)) for kind, title in _LEGACY_ROWS),
        ("fgo", "Fate/Grand Order", "Not available yet", TIER_EXPERIMENTAL),
        *(
            (game.kind, game.title, steamstore.DELIVERY_LABEL, TIER_VERIFIED)
            for game in steamstore.store_games()
        ),
    ]


def unavailable_games() -> list[tuple[str, str]]:
    """Catalog kinds this build could not load, as ``(kind, title)`` pairs.

    A kind the build leaves out on purpose is not a fault: hidden games are skipped.
    """
    unavailable = set(backends.unavailable()) - HELD_BACK_KINDS
    unavailable -= gated_off_kinds()
    if not hoyo_visible():
        unavailable -= HOYO_KINDS
    return [
        (kind, title)
        for kind, title, _delivery, _tier in _catalog_rows()
        if kind in unavailable or _needs_missing_steam(kind, unavailable)
    ]


def _needs_missing_steam(kind: str, unavailable: set[str]) -> bool:
    """A Steam Store tile (``steam-<appid>``) runs through the ``steam`` backend (#1207 b122)."""
    return "steam" in unavailable and steamstore.app_id_of(kind) is not None


def entries(
    *,
    installed_kinds: frozenset[str] = frozenset(),
    query: str = "",
    tier: str | None = None,
) -> list[StoreEntry]:
    """Build the available store entries, optionally filtered by title and tier."""
    unavailable = set(backends.unavailable()) | HELD_BACK_KINDS | gated_off_kinds()
    if not hoyo_visible():
        unavailable.update(HOYO_KINDS)

    needle = query.strip().casefold()
    result = []
    for kind, title, delivery, game_tier in _catalog_rows():
        if kind in unavailable or _needs_missing_steam(kind, unavailable):
            continue
        if tier is not None and game_tier != tier:
            continue
        group, variant = _VARIANTS.get(kind, ("", ""))
        if needle and needle not in title.casefold() and needle not in group.casefold():
            continue
        result.append(
            StoreEntry(
                kind=kind,
                available=kind != "fgo",
                title=title,
                tier=game_tier,
                tier_help=steamstore.TIER_HELP
                if steamstore.app_id_of(kind)
                else TIER_HELP[game_tier],
                delivery_label=delivery,
                # What a fresh install fetches, the same figure the install sheet names.
                size_bytes=backends.download_size_hint(kind),
                has_art=kind in ART
                or kind in publisher_art_kinds()
                or steamstore.app_id_of(kind) is not None,
                notice=backends.page_notice(kind),
                installed=kind in installed_kinds,
                group=group,
                variant=variant,
            )
        )
    # Builds of one game stay together, the most supported first; among equals the order they
    # are declared in ``_VARIANTS`` decides (Darkwinter before Haoplay), not their titles.
    order = {kind: rank for rank, kind in enumerate(_VARIANTS)}
    result.sort(
        key=lambda entry: (
            entry.tier != TIER_VERIFIED,
            (entry.group or entry.title).casefold(),
            order.get(entry.kind, 0),
            entry.title.casefold(),
        )
    )
    return result


@dataclass(frozen=True)
class StoreGame:
    """One game as the Store shows it: all of its builds, the most supported one first."""

    title: str
    entries: tuple[StoreEntry, ...]

    @property
    def primary(self) -> StoreEntry:
        return self.entries[0]

    @property
    def installed(self) -> bool:
        return any(entry.installed for entry in self.entries)


def store_games(
    *,
    installed_kinds: frozenset[str] = frozenset(),
    query: str = "",
    tier: str | None = None,
) -> list[StoreGame]:
    """:func:`entries` with the builds of one game gathered into a single game."""
    games: list[StoreGame] = []
    index: dict[str, int] = {}
    for entry in entries(installed_kinds=installed_kinds, query=query, tier=tier):
        if not entry.group:
            games.append(StoreGame(entry.title, (entry,)))
        elif entry.group in index:
            at = index[entry.group]
            games[at] = StoreGame(entry.group, (*games[at].entries, entry))
        else:
            index[entry.group] = len(games)
            games.append(StoreGame(entry.group, (entry,)))
    return games


def game_of(kind: str, *, installed_kinds: frozenset[str] = frozenset()) -> StoreGame | None:
    """The game ``kind`` is a build of, with every build (not narrowed by any filter)."""
    for game in store_games(installed_kinds=installed_kinds):
        if any(entry.kind == kind for entry in game.entries):
            return game
    return None


__all__ = ["StoreEntry", "StoreGame", "entries", "game_of", "store_games", "unavailable_games"]
