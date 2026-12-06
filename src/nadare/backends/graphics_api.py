# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The per-game "Graphics API" setting (#1940); the table is :mod:`nadare.core.graphicsapi`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import graphicsapi
from ..core.backends import Option
from .wine import profile_setting

#: The profile key.
KEY = "graphics_api"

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

    def _direct_argv(self, target: Path) -> list[str]:
        """The game's command line with the chosen API's switch right after the program.

        Runs below each game's own ``_direct_argv`` (Endfield wraps the result in its launch
        helper, which passes the arguments on as they are), so it sees every argument a game
        adds, WuWa's ``-dx12`` included, and replaces that game's API switches with the
        chosen one. Automatic, a stale value, or an API switch in Launch arguments leaves the
        command line untouched.
        """
        argv = list(super()._direct_argv(target))  # type: ignore[misc]
        chosen = graphicsapi.flags(self.kind, profile_setting(self.ctx.profile, KEY, None))
        if chosen is None or not argv:
            return argv
        known = graphicsapi.known_flags(self.kind)
        user: Any = self._extra_args("launch_args")
        if any(str(arg).lower() in known for arg in user):
            return argv  # the player chose the API in Launch arguments
        rest = [arg for arg in argv[1:] if str(arg).lower() not in known]
        return [argv[0], *chosen, *rest]

__all__ = ["KEY", "GraphicsApiMixin", "graphics_api_options"]
