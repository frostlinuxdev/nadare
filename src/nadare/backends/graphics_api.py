# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The per-game "Graphics API" setting (#1940); the table is :mod:`nadare.core.graphicsapi`."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ..core import graphicsapi
from ..core.backends import Option
from ..core.events import Event
from .wine import profile_setting

log = logging.getLogger(__name__)

#: The profile key.
KEY = "graphics_api"

#: Removed choice values whose one-time fallback note was already shown for this profile (#2286).
REMOVED_SEEN_KEY = "graphics_api_removed_seen"

_HELP = (
    "The graphics API the game is told to use (#1940). Automatic starts the game as Nadare "
    "always has. Try another one if the game crashes or draws wrongly. A matching switch in "
    "Launch arguments wins over this setting."
)
_VULKAN_HELP = (
    " Vulkan runs on your system's Vulkan driver directly, so the Renderer setting (DXVK or "
    "WineD3D) does not apply to it."
)


def graphics_api_options(kind: str) -> tuple[Option, ...]:
    """The setting for ``kind``, or nothing when the table has no entry for it."""
    choices = graphicsapi.choices(kind)
    if not choices:
        return ()
    vulkan = any(value == "vulkan" for _label, value in choices)
    return (
        Option(
            "graphics_api",
            "Graphics API",
            "choice",
            _HELP + (_VULKAN_HELP if vulkan else ""),
            default=graphicsapi.AUTOMATIC,
            choices=choices,
        ),
    )


def _seen_removed(profile: Any) -> list[str]:
    """Removed Graphics API choices already noted for ``profile`` (#2286)."""
    raw = profile_setting(profile, REMOVED_SEEN_KEY, None)
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def apply_choice(backend: Any, argv: list[str]) -> list[str]:
    """Add the profile's Graphics API switch to ``argv``; Automatic leaves it alone.

    Shared with backends that build their own command line (Silver Palace's handoff helper)
    and therefore never run the mixin's ``_direct_argv``.
    """
    saved = profile_setting(backend.ctx.profile, KEY, None)
    chosen = graphicsapi.flags(backend.kind, saved)
    if chosen is None or not argv:
        backend._maybe_note_removed_api(saved)
        return argv
    known = graphicsapi.known_flags(backend.kind)
    user: Any = backend._extra_args("launch_args")
    if any(str(arg).lower() in known for arg in user):
        return argv  # the player chose the API in Launch arguments
    return backend._api_argv(argv, chosen)


class GraphicsApiMixin:
    """Put the chosen API's switch on the game's command line; Automatic changes nothing."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Append the setting to the game's options, after the ones it declares itself."""
        super().__init_subclass__(**kwargs)
        options = tuple(getattr(cls, "options", ()))
        have = {option.key for option in options}
        cls.options = options + tuple(  # type: ignore[attr-defined]
            option
            for option in graphics_api_options(getattr(cls, "kind", ""))
            if option.key not in have
        )

    def _maybe_note_removed_api(self, saved: Any) -> None:
        """Tell the player once per profile when a saved choice was removed (#2286)."""
        note = graphicsapi.removed_note(self.kind, saved)
        if note is None or not isinstance(saved, str):
            return
        seen = _seen_removed(self.ctx.profile)
        if saved in seen:
            return
        log.info("%s: %s", self.display_name, note)
        self.ctx.emit(Event("step", f"{self.display_name}: {note}"))
        try:
            self.ctx.set(REMOVED_SEEN_KEY, [*seen, saved])
        except OSError:
            log.debug("could not remember the removed Graphics API note", exc_info=True)

    def _direct_argv(self, target: Path) -> list[str]:
        """The game's command line with the chosen API's switch right after the program.

        Runs below each game's own ``_direct_argv`` (Endfield wraps the result in its launch
        helper, which passes the arguments on as they are), so it sees every argument a game
        adds, WuWa's ``-dx12`` included, and replaces that game's API switches with the
        chosen one. Automatic, a stale value, or an API switch in Launch arguments leaves the
        command line untouched.
        """
        return apply_choice(self, list(super()._direct_argv(target)))  # type: ignore[misc]

    def _api_argv(self, argv: list[str], chosen: tuple[str, ...]) -> list[str]:
        """Put ``chosen`` on the game's command line, right after the program.

        A backend whose command starts a wrapper first (the Silver Palace handoff helper,
        whose first arguments name the mapping, not the game) overrides this to append the
        switch to the end instead, where the wrapper passes it on.
        """
        known = graphicsapi.known_flags(self.kind)
        rest = [arg for arg in argv[1:] if str(arg).lower() not in known]
        return [argv[0], *chosen, *rest]


__all__ = ["KEY", "REMOVED_SEEN_KEY", "GraphicsApiMixin", "graphics_api_options"]
