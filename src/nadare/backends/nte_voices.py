# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""NTE's voice language (#2373).

Kept out of :mod:`nadare.backends.direct_games` so that file stays under its size limit.
Each voice language is one optional tag in the game's file list, about 2 GB. The packs belong
to the same game version, so a finished sync records the choice in the version file; an
install whose record lacks the chosen pack shows as an update.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import diskspace
from ..core.backends import Option, Status
from .wine import profile_setting

OPTION_KEY = "nte_voice_packs"
#: Set in the version record by a sync that planned every non-voice tag (#2580). An install an
#: older Nadare updated to 1.6 or later lacks it, and lacks the files of those tags.
FULL_GAME_KEY = "nte_full_game"
#: The first version whose file list has non-voice optional tags.
FULL_GAME_SINCE = (1, 6)
DEFAULT = "en+ja"

#: value -> (label, tag in the file list, bytes). The file list names no language: the tags
#: follow the game's own voice menu order (Chinese, Japanese, English, Korean).
LANGUAGES: dict[str, tuple[str, str, int]] = {
    "en": ("English", "pakchunk103", 2_036_916_728),
    "ja": ("Japanese", "pakchunk102", 1_911_860_029),
    "zh": ("Chinese", "pakchunk101", 1_988_285_933),
    "ko": ("Korean", "pakchunk104", 2_225_312_503),
}
ALL_BYTES = sum(size for _label, _tag, size in LANGUAGES.values())
#: Choices of more than one pack: value -> (label, languages). The default is the two most
#: played voice languages.
BUNDLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "en+ja": ("English and Japanese", ("en", "ja")),
}

VOICE_OPTION = Option(
    OPTION_KEY,
    "Voice language",
    "choice",
    "The voice pack Nadare downloads, about 2 GB each. Pick the same language in the "
    "game's settings. Another choice is downloaded at the next Update.",
    default=DEFAULT,
    choices=tuple((label, value) for value, (label, _langs) in BUNDLES.items())
    + tuple((label, value) for value, (label, _tag, _size) in LANGUAGES.items())
    + (("All languages", "all"), ("None", "none")),
)


def languages_of(value: object) -> frozenset[str]:
    """The voice languages a choice (or a recorded choice) stands for."""
    if value == "all":
        return frozenset(LANGUAGES)
    if value in BUNDLES:
        return frozenset(BUNDLES[value][1])  # type: ignore[index]
    if value in LANGUAGES:
        return frozenset((value,))  # type: ignore[arg-type]
    return frozenset()


def pack_bytes(value: str) -> int:
    """The download size of ``value``'s voice packs."""
    return sum(LANGUAGES[lang][2] for lang in languages_of(value))


def _packs_name(langs: frozenset[str]) -> str:
    if langs == frozenset(LANGUAGES):
        return "all voice packs"
    names = [LANGUAGES[lang][0] for lang in LANGUAGES if lang in langs]
    if len(names) == 1:
        return f"{names[0]} voice pack"
    return f"{', '.join(names[:-1])} and {names[-1]} voice packs"


def install_sizes(game_bytes: int) -> dict[str, int]:
    """Each choice's whole download, for the install dialog."""
    return {value: game_bytes + pack_bytes(value) for _label, value in VOICE_OPTION.choices}


def _version_tuple(version: object) -> tuple[int, ...]:
    """``"1.6.2"`` as ``(1, 6, 2)``; anything else as ``()``, which is older than any version."""
    try:
        return tuple(int(part) for part in str(version).split("."))
    except ValueError:
        return ()


def _missing(recorded: object, chosen: str) -> frozenset[str]:
    """The chosen languages the recorded sync did not fetch."""
    return languages_of(chosen) - languages_of(recorded)


class NteVoicesMixin:
    """Passes the voice choice to the plan and offers a missing pack as an update."""

    install_choice = OPTION_KEY

    def _voice_packs(self) -> str:
        saved = str(profile_setting(self.ctx.profile, OPTION_KEY, DEFAULT) or "")  # type: ignore[attr-defined]
        saved = saved.strip().lower()
        known = saved in LANGUAGES or saved in BUNDLES or saved in ("all", "none")
        return saved if known else DEFAULT

    def plan_kwargs(self) -> dict[str, Any]:
        chosen = self._voice_packs()
        if chosen in ("all", "none"):
            return {"tags": chosen}
        if chosen in BUNDLES:
            return {"tags": tuple(LANGUAGES[lang][1] for lang in BUNDLES[chosen][1])}
        return {"tags": (LANGUAGES[chosen][1],)}

    def _version_record_extra(self, manifest: Any) -> dict[str, Any]:
        extra = dict(super()._version_record_extra(manifest))  # type: ignore[misc]
        extra[OPTION_KEY] = self._voice_packs()
        extra[FULL_GAME_KEY] = True
        return extra

    def _direct_status_parts(
        self, target: Path | None, incomplete: bool
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        additions, version, early = super()._direct_status_parts(target, incomplete)  # type: ignore[misc]
        if early is not None or not version or additions.get("update_available"):
            return additions, version, early
        record = self._read_version_file() or {}  # type: ignore[attr-defined]
        chosen = self._voice_packs()
        # A record without the key is from before #2373: those installs have no voice pack.
        if not record.get(FULL_GAME_KEY) and _version_tuple(version) >= FULL_GAME_SINCE:
            additions["update_available"] = True
            additions["pending_game_files"] = True
            additions["latest_version"] = f"files missing from {version}"
            return additions, version, early
        missing = _missing(record.get(OPTION_KEY), chosen)
        if missing:
            size = diskspace.human_size(sum(LANGUAGES[lang][2] for lang in missing))
            name = _packs_name(missing)
            additions["update_available"] = True
            additions["pending_voice_packs"] = True
            additions["latest_version"] = f"{name} (about {size})"
        return additions, version, early


__all__ = [
    "BUNDLES",
    "DEFAULT",
    "FULL_GAME_KEY",
    "LANGUAGES",
    "OPTION_KEY",
    "VOICE_OPTION",
    "NteVoicesMixin",
]
