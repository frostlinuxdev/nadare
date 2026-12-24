# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Backend kind identity and storage classification, without implementations.

``direct-<game>`` kinds install straight from the publisher's API;
``launcher-<game>`` kinds run the publisher's own launcher under Wine; ``native-<game>``
kinds are the game's own Linux build (no Wine, no prefix). The backend registry,
persistence, the Add Game wizard, runner defaults and library labels can use this metadata
without loading any backend. ``tests/test_direct_backend.py`` checks it against
:mod:`nadare.backends`.
"""

from __future__ import annotations

import os
from typing import Literal

#: kind -> (class name in ``nadare.backends.direct``, title, install root, sub-folder, exe)
_DIRECT: dict[str, tuple[str, str, str, str, str]] = {
    "direct-bd2": (
        "BrownDust2Backend",
        "Brown Dust 2",
        "drive_c/Games",
        "BrownDust2",
        "BrownDust II.exe",
    ),
    "direct-aethergazer": (
        "AetherGazerBackend",
        "Aether Gazer",
        "drive_c/Games",
        "AetherGazer",
        "AetherGazer.exe",
    ),
    "direct-dna": (
        "DnaBackend",
        "Duet Night Abyss",
        "drive_c/Games",
        "DuetNightAbyss",
        "EM.exe",
    ),
    "direct-tof": (
        "TofBackend",
        "Tower of Fantasy",
        "drive_c/Games",
        "TowerOfFantasy",
        "Client/WindowsNoEditor/Hotta/Binaries/Win64/QRSL.exe",
    ),
    "direct-r1999": (
        "R1999Backend",
        "Reverse: 1999",
        "drive_c/Games",
        "Reverse1999",
        "reverse1999.exe",
    ),
    "direct-strinova": (
        "StrinovaBackend",
        "Strinova",
        "drive_c/Games",
        "Strinova",
        "Strinova.exe",
    ),
    "direct-snowbreak": (
        "SnowbreakBackend",
        "Snowbreak: Containment Zone",
        "drive_c/Games",
        "Snowbreak",
        "Game/Binaries/Win64/Game.exe",
    ),
    "direct-bpsr": (
        "BpsrBackend",
        "Blue Protocol: Star Resonance",
        "drive_c/Games",
        "BlueProtocolStarResonance",
        "BPSR.exe",
    ),
    "direct-mongil": (
        "MongilBackend",
        "Mongil: Star Dive",
        "drive_c/Games",
        "MongilStarDive",
        "STARDIVE.exe",
    ),
    "direct-wuwa": (
        "WutheringWavesBackend",
        "Wuthering Waves",
        "drive_c/Games",
        "WutheringWaves",
        "Wuthering Waves.exe",
    ),
    "direct-gfl2": (
        "Gfl2Backend",
        "Girls' Frontline 2: Exilium (Darkwinter build)",
        "drive_c/Games",
        "GF2Exilium",
        "GF2_Exilium.exe",
    ),
    "direct-endfield": (
        "EndfieldBackend",
        "Arknights: Endfield",
        "drive_c/Games",
        "ArknightsEndfield",
        "Endfield.exe",
    ),
    "direct-pgr": (
        "PgrBackend",
        "Punishing: Gray Raven",
        "drive_c/Games",
        "PunishingGrayRaven",
        "PGR.exe",
    ),
    "direct-nte": (
        "NteDirectBackend",
        "Neverness to Everness",
        "drive_c/Games",
        "NevernessToEverness",
        "Client/WindowsNoEditor/HT/Binaries/Win64/HTGame.exe",
    ),
    "direct-gfl2-haoplay": (
        "Gfl2HaoplayBackend",
        "Girls' Frontline 2 (Haoplay global build)",
        "drive_c/Games",
        "GF2Haoplay",
        "GF2_Exilium.exe",
    ),
    "direct-genshin": (
        "GenshinBackend",
        "Genshin Impact",
        "drive_c/Games",
        "GenshinImpact",
        "GenshinImpact.exe",
    ),
    "direct-hsr": (
        "StarRailBackend",
        "Honkai: Star Rail",
        "drive_c/Games",
        "HonkaiStarRail",
        "StarRail.exe",
    ),
    "direct-hi3": (
        "Hi3Backend",
        "Honkai Impact 3rd",
        "drive_c/Games",
        "HonkaiImpact3rd",
        "BH3.exe",
    ),
    "direct-zzz": (
        "ZenlessBackend",
        "Zenless Zone Zero",
        "drive_c/Games",
        "ZenlessZoneZero",
        "ZenlessZoneZero.exe",
    ),
    "direct-petit-planet": (
        "PetitPlanetBackend",
        "Petit Planet",
        "drive_c/Games",
        "PetitPlanet",
        "PetitPlanet.exe",
    ),
    "direct-silverpalace": (
        "SilverPalaceBackend",
        "Silver Palace",
        "drive_c/Games",
        "SilverPalace",
        "SilverPalaceClient.exe",
    ),
}

#: kind -> (class name in ``nadare.backends.launcher``, title, install root, sub-folder,
#: launcher exe)
_LAUNCHER: dict[str, tuple[str, str, str, str, str]] = {
    "launcher-nikke": (
        "NikkeBackend",
        "NIKKE: Goddess of Victory",
        "drive_c",
        "NIKKE",
        "nikke_launcher.exe",
    ),
}

#: kind -> (class name in ``nadare.backends.native``, title, install root, sub-folder, file).
#: A native game is the game's own Linux build: no Wine prefix, and the one file sits directly
#: in the game folder's ``install/`` folder, so the root and sub-folder are empty.
_NATIVE: dict[str, tuple[str, str, str, str, str]] = {
    "native-osu": ("OsuBackend", "osu!", "", "", "osu.AppImage"),
}

#: Kinds Nadare no longer offers -> (game, the direct kind to install instead). The catalog is
#: direct-only; NIKKE keeps its launcher because its sign-in needs it.
RETIRED_KINDS: dict[str, tuple[str, str]] = {
    "launcher-tower-of-fantasy": ("Tower of Fantasy", "direct-tof"),
    "launcher-strinova": ("Strinova", "direct-strinova"),
    "launcher-nte": ("Neverness to Everness", "direct-nte"),
    "launcher-gfl2-haoplay": ("Girls' Frontline 2", "direct-gfl2-haoplay"),
    "launcher-silverpalace": ("Silver Palace", "direct-silverpalace"),
}

#: Steam app id (or ``None``) whose store art a catalog game uses; the publisher's own page
#: supplies the cover when there is none (see ``artwork._PUBLISHER_OGP``). Every catalog kind
#: has a key.
ART: dict[str, int | None] = {
    "direct-bd2": None,
    "direct-aethergazer": None,
    "direct-mongil": None,
    "direct-dna": 3950020,
    "direct-r1999": 3092660,
    "direct-snowbreak": 2668080,
    "direct-tof": 2064650,
    "direct-strinova": 1282270,
    "direct-bpsr": 3681810,
    "direct-wuwa": 3513350,
    "direct-pgr": 4125930,
    "direct-gfl2": 3347400,
    "direct-endfield": 4732690,
    "direct-nte": 4508340,
    "direct-gfl2-haoplay": 3308670,
    "direct-genshin": None,
    "direct-hsr": None,
    "direct-hi3": None,
    "direct-zzz": 4162040,
    "direct-petit-planet": None,
    "launcher-nikke": None,
    "direct-silverpalace": None,
}

DIRECT_KINDS = frozenset(_DIRECT)
LAUNCHER_KINDS = frozenset(_LAUNCHER)
NATIVE_KINDS = frozenset(_NATIVE)
#: Every kind the catalog adds whose game runs through a Wine/Proton prefix.
CATALOG_KINDS = DIRECT_KINDS | LAUNCHER_KINDS

#: kind -> "module:Class" for the registry.
CATALOG_BACKENDS: dict[str, str] = {
    **{kind: f"nadare.backends.direct:{row[0]}" for kind, row in _DIRECT.items()},
    **{kind: f"nadare.backends.launcher:{row[0]}" for kind, row in _LAUNCHER.items()},
}

#: Native catalog games (the game's own Linux build; no Wine prefix, no runner).
NATIVE_BACKENDS: dict[str, str] = {
    kind: f"nadare.backends.native:{row[0]}" for kind, row in _NATIVE.items()
}

#: All builtin targets. Storage identity never depends on importing these modules.
BUILTIN_BACKENDS: dict[str, str] = {
    "stove-czn": "nadare.backends.czn.backend:CznBackend",
    "wine": "nadare.backends.wine:WineBackend",
    "steam": "nadare.backends.steam:SteamBackend",
    "arknights-yostar": "nadare.backends.arknights:ArknightsBackend",
    "stellasora-yostar": "nadare.backends.stellasora:StellaSoraBackend",
    "hbr-yostar": "nadare.backends.hbr:HbrBackend",
    "azurpromilia-jp-yostar": "nadare.backends.azurpromilia:AzurPromiliaBackend",
    **CATALOG_BACKENDS,
    **NATIVE_BACKENDS,
}

#: Each generic profile is a different game; any number of profiles is allowed.
#: ``script`` no longer runs; an old settings file can still name it until it is retired.
UNLIMITED_KINDS = frozenset({"wine", "script", "steam"})

StorageClass = Literal["catalog", "generic"]

# Broader than the Store's CATALOG_KINDS: older CZN/Yostar kinds and registered
# custom games have always used catalog storage too.
_STORAGE_CLASSES: dict[str, StorageClass] = {
    kind: "generic" if kind in UNLIMITED_KINDS else "catalog" for kind in BUILTIN_BACKENDS
}


def register_storage_kind(kind: str) -> None:
    """Record the historical storage default for a custom registered implementation.

    Registration supplies identity only, never the implementation itself. Generic and
    retired names retain their historical meaning even if an implementation registers them.
    """
    if kind and kind not in RETIRED_KINDS:
        _STORAGE_CLASSES.setdefault(kind, "generic" if kind in UNLIMITED_KINDS else "catalog")


def storage_class(kind: object) -> StorageClass | None:
    """Storage identity, or None for unknown, retired or damaged kinds; no imports."""
    if not isinstance(kind, str) or kind in RETIRED_KINDS:
        return None
    return _STORAGE_CLASSES.get(kind)


def one_per_game(kind: object) -> bool:
    """Catalog storage has one profile per game, including unavailable implementations."""
    return storage_class(kind) == "catalog"


#: Wizard rows: (kind, title, install root, sub-folder, exe), direct games first.
DIRECT_WIZARD: tuple[tuple[str, str, str, str, str], ...] = tuple(
    (kind, *row[1:]) for kind, row in _DIRECT.items()
)
LAUNCHER_WIZARD: tuple[tuple[str, str, str, str, str], ...] = tuple(
    (kind, *row[1:]) for kind, row in _LAUNCHER.items()
)
NATIVE_WIZARD: tuple[tuple[str, str, str, str, str], ...] = tuple(
    (kind, *row[1:]) for kind, row in _NATIVE.items()
)

#: Support tiers shown as a badge in the Add Game wizard. A kind is Verified once a
#: maintainer has installed it through Nadare and played it past the title screen on a
#: real machine; every other catalog kind is Experimental. (A Community tier for
#: reviewed third-party entries is planned but has no entries yet.)
TIER_VERIFIED = "Verified"
TIER_EXPERIMENTAL = "Experimental"
VERIFIED_KINDS = frozenset(
    {
        "direct-bd2",
        "direct-aethergazer",
        "direct-pgr",
        "direct-gfl2",
        "direct-hi3",
        "direct-endfield",
        "direct-nte",
        "direct-mongil",
        "direct-genshin",
        "direct-hsr",
        "direct-zzz",
        "direct-wuwa",
        "direct-gfl2-haoplay",
        "launcher-nikke",
        "direct-silverpalace",
        "direct-r1999",
        "native-osu",
        "direct-dna",
        "direct-petit-planet",
        "arknights-yostar",
        "azurpromilia-jp-yostar",
        "stove-czn",
        "stellasora-yostar",
    }
)

#: HoYo's games. They are offered like the rest; ``NADARE_HIDE_HOYO=1`` keeps them out of the
#: Add Game wizard and the published catalog (a profile that already exists still works).
HOYO_KINDS = frozenset(
    {"direct-genshin", "direct-hsr", "direct-hi3", "direct-zzz", "direct-petit-planet"}
)


#: Games that are not offered for new installs in this build, because they cannot start yet.
#: A profile that already exists still loads, updates and can be removed. Strinova starts
#: through its own launcher (#1819), but that launcher patches the game behind Nadare's back
#: and its download server often does not answer, so it is held back again (#1905).
HELD_BACK_KINDS: frozenset[str] = frozenset({"direct-strinova"})


def hoyo_visible() -> bool:
    """True when the HoYo games should be offered for new profiles."""
    return os.environ.get("NADARE_HIDE_HOYO") != "1"


#: Silver Palace: offered like any catalog game since its announcement (#1979);
#: ``NADARE_SILVERPALACE=0`` hides it from new installs again.
SILVERPALACE_KINDS: frozenset[str] = frozenset({"direct-silverpalace"})


def silverpalace_visible() -> bool:
    """True when Silver Palace should be offered (unless ``NADARE_SILVERPALACE=0``)."""
    return os.environ.get("NADARE_SILVERPALACE") != "0"


def gated_off_kinds() -> frozenset[str]:
    """Catalog kinds registered but switched off; ``NADARE_SILVERPALACE=0`` hides Silver Palace."""
    return frozenset() if silverpalace_visible() else SILVERPALACE_KINDS


def tier_of(kind: str) -> str:
    """The support tier of a catalog ``kind``."""
    return TIER_VERIFIED if kind in VERIFIED_KINDS else TIER_EXPERIMENTAL


#: Tooltip per tier.
TIER_HELP = {
    TIER_VERIFIED: "Installed through Nadare and played on a real machine by a maintainer.",
    TIER_EXPERIMENTAL: (
        "Community-tested at best; it may break when the publisher changes something."
    ),
}

#: Friendly labels for cards and pages.
DIRECT_LABEL = "Direct download"
#: What a direct download means, said once for the Store dialog and the Add Game wizard.
DIRECT_HELP = "Installs straight from the publisher's servers, without their launcher."
#: Direct kinds whose game only starts through the publisher's launcher (#1979).
DIRECT_HELP_BY_KIND: dict[str, str] = {
    "direct-silverpalace": (
        "Downloads the game from the publisher's servers; the publisher's launcher starts it."
    ),
}


def direct_help(kind: str) -> str:
    """The one-line delivery explanation for direct kind ``kind``."""
    return DIRECT_HELP_BY_KIND.get(kind, DIRECT_HELP)
LAUNCHER_LABEL = "Publisher's launcher"
NATIVE_LABEL = DIRECT_LABEL  # Nadare downloads it itself, as for the direct games
