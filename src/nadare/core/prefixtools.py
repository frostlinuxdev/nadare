# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Windows tools Nadare may start inside a game's Wine/Proton prefix (#1944).

A fixed allow-list: Settings has one button per name, and nothing else can be run
through :meth:`PrefixToolsMixin.run_prefix_tool`. The tools start through the
backend's own ``_run_in_prefix``, so they get the same runner, environment and
prefix as the game's install helpers.
"""

from __future__ import annotations

from . import process
from .backends import BackendError

#: Tool name -> the argv Wine needs. ``wineconsole cmd`` shows a console window;
#: a bare ``cmd`` has nowhere to show its output.
PREFIX_TOOLS: dict[str, tuple[str, ...]] = {
    "winecfg": ("winecfg",),
    "regedit": ("regedit",),
    "cmd": ("wineconsole", "cmd"),
    "control": ("control",),
}


class PrefixToolsMixin:
    """Gives a Wine/Proton backend :meth:`run_prefix_tool` (see the module text)."""

    def run_prefix_tool(self, name: str) -> int:
        """Run the listed tool ``name`` in this profile's prefix and return its exit code."""
        argv = PREFIX_TOOLS.get(name)
        if argv is None:
            raise BackendError("Nadare does not run that tool in a game's Windows prefix.")
        # Only a running game blocks them: they change the prefix, never the game's files, so
        # the refusals that protect those (#1943's Steam-managed folders) do not apply.
        if self._game_running():
            raise BackendError("Stop the game before opening its Windows tools", 8)
        # A predownload only writes the cache, so it may still run (same rule as a launch).
        if process.launch_blocked(self.ctx.name):
            raise BackendError(process.OPERATION_BUSY.format(name=self.ctx.name))
        self.info(f"opening {name} in the game's Windows prefix")
        return self._run_in_prefix(list(argv))


__all__ = ["PREFIX_TOOLS", "PrefixToolsMixin"]
