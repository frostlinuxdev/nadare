# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""ZZZ's content packages as part of the install (#2197).

Kept out of :mod:`nadare.backends.direct_games` so that file stays under its size limit.
"""

from __future__ import annotations

from typing import Any

from ..core import directdl
from ..core.backends import Option
from ..core.config import as_bool
from .wine import profile_setting

CONTENT_PACKS_KEY = "zzz_content_packs"

CONTENT_PACKS_OPTION = Option(
    CONTENT_PACKS_KEY,
    "Story and video packages",
    "bool",
    "Installs the game's story chapters and cutscene videos (about 22 GB) with the game, so "
    "it does not download them itself after the first sign-in. Turned off, Nadare leaves "
    "these files to the game.",
    default=True,
)


class ContentPacksMixin:
    """Passes ``content_packs=False`` when turned off or on a pre-#2197 install (#2265)."""

    def _has_content_packs(self) -> bool:
        try:
            return any(
                (self.install_dir() / directdl.STATE_DIR).glob("sophon-*-pack-*.done")  # type: ignore[attr-defined]
            )
        except OSError:
            return False

    def _content_packs_default(self) -> bool:
        return not (bool(self._read_version_file()) and not self._has_content_packs())  # type: ignore[attr-defined]

    def option_default(self, option: Option) -> Any:
        if option.key == CONTENT_PACKS_KEY:
            return self._content_packs_default()
        return super().option_default(option)  # type: ignore[misc]

    def plan_kwargs(self) -> dict[str, Any]:
        kwargs = dict(super().plan_kwargs())  # type: ignore[misc]
        saved = as_bool(profile_setting(self.ctx.profile, CONTENT_PACKS_KEY, None), None)  # type: ignore[attr-defined]
        if saved is False or (saved is None and not self._content_packs_default()):
            kwargs["content_packs"] = False
        return kwargs


__all__ = ["CONTENT_PACKS_KEY", "CONTENT_PACKS_OPTION", "ContentPacksMixin"]
