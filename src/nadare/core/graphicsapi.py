# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Which graphics API a game is told to use, and the launch switch that says so (#1940).

One table, keyed by backend kind: the APIs each game accepts and the switch for each. A game
not in the table offers no choice. "auto" (the default) adds nothing, so the command line is
exactly what it was before the setting existed; a saved value the table no longer offers
counts as "auto".
"""

from __future__ import annotations

from typing import Any

#: The value meaning "leave the game's command line as it is".
AUTOMATIC = "auto"

#: Unity's own switches, for the Unity games that take both DirectX versions.
_UNITY_DX = (
    ("dx11", "DirectX 11", ("-force-d3d11",)),
    ("dx12", "DirectX 12", ("-force-d3d12",)),
)

#: kind -> ((value, label, switches), ...), in the order Settings lists them.
TABLE: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    # Unreal: the launcher stub passes -dx12, which Automatic keeps (#1940).
    "direct-wuwa": (
        ("dx11", "DirectX 11", ("-dx11",)),
        ("dx12", "DirectX 12", ("-dx12",)),
    ),
    # Unity; DirectX 11 is the fallback #670 needed on some GPUs.
    "direct-endfield": (
        ("vulkan", "Vulkan", ("-force-vulkan",)),
        ("dx11", "DirectX 11", ("-force-d3d11",)),
    ),
    # ZZZ reads its own switches, not Unity's.
    "direct-zzz": (
        ("dx11", "DirectX 11", ("-use-d3d11",)),
        ("dx12", "DirectX 12", ("-use-d3d12",)),
    ),
    "direct-pgr": _UNITY_DX,
    "stellasora-yostar": _UNITY_DX,
}


#: Games whose page also offers the choice, next to the play button (#2219). The page writes the
#: same setting as Settings. ZZZ: some drivers hang its DirectX 12 loading screen.
ON_PAGE: frozenset[str] = frozenset({"direct-zzz"})


def page_choices(kind: str) -> tuple[tuple[str, str], ...]:
    """The game page's choices for ``kind`` (as :func:`choices`); empty if not on the page."""
    return choices(kind) if kind in ON_PAGE else ()


def choices(kind: str) -> tuple[tuple[str, str], ...]:
    """Settings choices ``(label, value)`` for ``kind``, Automatic first; empty if none."""
    entries = TABLE.get(kind)
    if not entries:
        return ()
    return (("Automatic", AUTOMATIC), *((label, value) for value, label, _ in entries))


def flags(kind: str, value: Any) -> tuple[str, ...] | None:
    """The switches ``value`` adds for ``kind``; ``None`` for Automatic or a stale value."""
    for entry_value, _label, switches in TABLE.get(kind, ()):
        if value == entry_value:
            return switches
    return None


def known_flags(kind: str) -> frozenset[str]:
    """Every API switch ``kind`` accepts, lower-cased (a player's own one wins)."""
    return frozenset(
        switch.lower() for _value, _label, switches in TABLE.get(kind, ()) for switch in switches
    )


__all__ = ["AUTOMATIC", "ON_PAGE", "TABLE", "choices", "flags", "known_flags", "page_choices"]
