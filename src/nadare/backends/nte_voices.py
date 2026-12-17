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
DEFAULT = "en"

#: value -> (label, tag in the file list, bytes). The file list names no language: the tags
#: follow the game's own voice menu order (Chinese, Japanese, English, Korean).
LANGUAGES: dict[str, tuple[str, str, int]] = {
    "en": ("English", "pakchunk103", 2_036_916_728),
    "ja": ("Japanese", "pakchunk102", 1_911_860_029),
    "zh": ("Chinese", "pakchunk101", 1_988_285_933),
    "ko": ("Korean", "pakchunk104", 2_225_312_503),
}
ALL_BYTES = sum(size for _label, _tag, size in LANGUAGES.values())

VOICE_OPTION = Option(
    OPTION_KEY,
    "Voice language",
    "choice",
    "The voice pack Nadare downloads, about 2 GB each. Pick the same language in the "
    "game's settings. Another choice is downloaded at the next Update.",
    default=DEFAULT,
    choices=tuple((label, value) for value, (label, _tag, _size) in LANGUAGES.items())
    + (("All languages", "all"), ("None", "none")),
)


def pack_bytes(value: str) -> int:
    """The download size of ``value``'s voice packs."""
    if value == "all":
        return ALL_BYTES
    return LANGUAGES[value][2] if value in LANGUAGES else 0


def install_sizes(game_bytes: int) -> dict[str, int]:
    """Each choice's whole download, for the install dialog."""
    return {value: game_bytes + pack_bytes(value) for _label, value in VOICE_OPTION.choices}


def _covers(recorded: object, chosen: str) -> bool:
    return chosen == "none" or recorded == chosen or recorded == "all"


class NteVoicesMixin:
    """Passes the voice choice to the plan and offers a missing pack as an update."""

    install_choice = OPTION_KEY

    def _voice_packs(self) -> str:
        saved = str(profile_setting(self.ctx.profile, OPTION_KEY, DEFAULT) or "")  # type: ignore[attr-defined]
        saved = saved.strip().lower()
        return saved if saved in LANGUAGES or saved in ("all", "none") else DEFAULT

    def plan_kwargs(self) -> dict[str, Any]:
        chosen = self._voice_packs()
        if chosen in ("all", "none"):
            return {"tags": chosen}
        return {"tags": (LANGUAGES[chosen][1],)}

    def _version_record_extra(self, manifest: Any) -> dict[str, Any]:
        extra = dict(super()._version_record_extra(manifest))  # type: ignore[misc]
        extra[OPTION_KEY] = self._voice_packs()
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
        if not _covers(record.get(OPTION_KEY), chosen):
            size = diskspace.human_size(pack_bytes(chosen))
            name = "all voice packs" if chosen == "all" else f"{LANGUAGES[chosen][0]} voice pack"
            additions["update_available"] = True
            additions["pending_voice_packs"] = True
            additions["latest_version"] = f"{name} (about {size})"
        return additions, version, early


__all__ = ["DEFAULT", "LANGUAGES", "OPTION_KEY", "VOICE_OPTION", "NteVoicesMixin"]
