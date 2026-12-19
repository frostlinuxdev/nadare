# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Which graphics API a game is told to use, and the launch switch that says so (#1940).

Each game's first entry is its recommendation (#2468). The old "auto" and an unset
choice retain the original launch arguments, except for ZZZ's tried DirectX 11 path.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import gamelogs

#: Legacy profile value. It is no longer offered as a choice.
AUTOMATIC = "auto"

#: kind -> ((value, label, switches), ...), recommendation first (#2468).
TABLE: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    # Unreal: WuWa's stub passes -dx12. Silver Palace uses DX12 by default.
    "direct-wuwa": (
        ("dx12", "DirectX 12", ("-dx12",)),
        ("dx11", "DirectX 11", ("-dx11",)),
    ),
    # Unity; runs Vulkan when no switch is given. DirectX 12 is not offered: untested (#2468).
    "direct-endfield": (
        ("vulkan", "Vulkan", ("-force-vulkan",)),
        ("dx11", "DirectX 11", ("-force-d3d11",)),
    ),
    "direct-silverpalace": (
        ("dx12", "DirectX 12", ("-dx12",)),
        ("dx11", "DirectX 11", ("-dx11",)),
    ),
    # ZZZ reads its own switches, not Unity's.
    "direct-zzz": (
        ("dx11", "DirectX 11", ("-use-d3d11",)),
        ("dx12", "DirectX 12 (beta)", ("-use-d3d12",)),
    ),
    "direct-pgr": (
        ("dx11", "DirectX 11", ("-force-d3d11",)),
        ("dx12", "DirectX 12", ("-force-d3d12",)),
    ),
    # Unity; DirectX 12 crashes under Proton when Vuplex 3D WebView opens an in-game page (#2286).
    "stellasora-yostar": (("dx11", "DirectX 11", ("-force-d3d11",)),),
}


#: Removed choices that older profiles may still have saved: ``(kind, value) -> note`` (#2286).
#: Keep the original command line and show the recommendation with a one-time note.
REMOVED: dict[tuple[str, str], str] = {
    (
        "stellasora-yostar",
        "dx12",
    ): (
        "DirectX 12 was removed for Stella Sora because it crashes when in-game pages open. "
        "Using DirectX 11 instead."
    ),
    # Offered only in 0.1.0b38 release candidates (#2468).
    ("direct-endfield", "dx12"): (
        "DirectX 12 is not offered for Arknights: Endfield, which runs on Vulkan. Using Vulkan "
        "instead."
    ),
}


#: Games whose page also offers the choice, next to the play button (#2219). The page writes the
#: same setting as Settings. ZZZ's DirectX 12 mode is newer.
ON_PAGE: frozenset[str] = frozenset({"direct-zzz", "direct-silverpalace"})


def page_choices(kind: str) -> tuple[tuple[str, str], ...]:
    """The game page's choices for ``kind`` (as :func:`choices`); empty if not on the page."""
    return choices(kind) if kind in ON_PAGE else ()


def choices(kind: str) -> tuple[tuple[str, str], ...]:
    """Settings and game page labels, recommendation first."""
    result = []
    for index, (value, label, _) in enumerate(TABLE.get(kind, ())):
        if index == 0:
            label += " (recommended)"
        elif value == "dx11":
            label += " (older GPUs)"
        result.append((label, value))
    return tuple(result)


def help_text(kind: str) -> str:
    text = (
        "DirectX 12 is usually faster on current GPUs. DirectX 11 is lighter and steadier "
        "on older GPUs and some drivers. "
    )
    if kind == "direct-zzz":
        text += "ZZZ's newer DirectX 12 mode works, but DirectX 11 is the tried and tested path. "
    text += (
        "Switching API rebuilds the shader cache once (VKD3D for DirectX 12, DXVK for "
        "DirectX 11). A matching switch in Launch arguments wins over this setting."
    )
    if any(value == "vulkan" for _, value in choices(kind)):
        text += (
            " Vulkan runs on your system's Vulkan driver directly, so the Renderer setting "
            "(DXVK or WineD3D) does not apply to it."
        )
    return text


def flags(kind: str, value: Any) -> tuple[str, ...] | None:
    """Explicit choices add switches. Legacy defaults leave the command alone except ZZZ."""
    if kind == "direct-zzz" and value in (None, AUTOMATIC):
        value = TABLE[kind][0][0]
    for entry_value, _label, switches in TABLE.get(kind, ()):
        if value == entry_value:
            return switches
    return None


def known_flags(kind: str) -> frozenset[str]:
    """Every API switch ``kind`` accepts, lower-cased (a player's own one wins)."""
    return frozenset(
        switch.lower() for _value, _label, switches in TABLE.get(kind, ()) for switch in switches
    )


def override_choice(kind: str, launch_args: Iterable[str]) -> str | None:
    """The API key forced by ``launch_args`` for ``kind``, or ``None`` if none matches (#2284)."""
    by_flag = {
        switch.lower(): entry_value
        for entry_value, _label, switches in TABLE.get(kind, ())
        for switch in switches
    }
    if not by_flag:
        return None
    forced: str | None = None
    for arg in launch_args:
        matched = by_flag.get(str(arg).lower())
        if matched is not None:
            forced = matched
    return forced


def describe_launch(
    kind: str,
    value: Any,
    launch_args: Iterable[str] = (),
) -> tuple[str, str] | None:
    """``(effective_key, header_value)`` for the run log, or ``None`` if ``kind`` has no choice.

    ``effective_key`` is the API actually requested (an override in ``launch_args`` wins over the
    profile choice, with the recommendation as fallback). ``header_value`` is the value for
    the ``graphics_api:`` header field, including the added switch(es) or launch-args override
    (#2284).
    """
    if kind not in TABLE:
        return None
    added = flags(kind, value)
    choice = str(value) if added and value not in (None, AUTOMATIC) else TABLE[kind][0][0]
    forced = override_choice(kind, launch_args)
    if forced is not None:
        return forced, f"{choice} (launch args force {forced})"
    if added:
        return choice, f"{choice} ({' '.join(added)})"
    return choice, choice


def removed_note(kind: str, value: Any) -> str | None:
    """One-time note for a removed choice ``value`` on ``kind``, or ``None`` (#2286)."""
    if not isinstance(value, str):
        return None
    return REMOVED.get((kind, value))


#: RendererProbe label -> Graphics API id (#2284). Labels that cannot identify an API
#: (WineD3D, OpenGL, unknown) stay unmapped so callers report ``unknown`` instead of guessing.
_RENDERER_TO_API: dict[str, str] = {
    "VKD3D on Vulkan": "dx12",
    "DXVK on Vulkan": "dx11",
    "Vulkan": "vulkan",
}

#: Unity Player.log graphics device lines (#2284).
_UNITY_API_RE = re.compile(
    r"""(?imx)
    ^\s*(?:
        Version:\s*(?P<ver>Direct3D\s*12(?:\.\d+)?|Direct3D\s*11(?:\.\d+)?|Vulkan)\b
        | SystemInfo\.graphicsDeviceType\s*[:=]\s*(?P<sys>Direct3D\s*12|Direct3D\s*11|Vulkan)\b
        | (?P<vk>
            \[Vulkan\s+init\]
            | Vulkan:\s*(?:$|(?:API|device|Renderer|Vendor|Version)\b)
            | Vulkan\s+(?:API\b|device\s*:|adapter\b)
            | supported\s+format\s*:.*?\(\s*colorspace\s*:\s*10001040\d{2}\s*\)
        )
    )
    """
)

#: Unreal Saved/Logs RHI lines (#2284).
_UNREAL_API_RE = re.compile(
    r"""(?ix)
    (?:
        (?:(?:Using\s+Default|Default|Using|Selected|Loaded)\s+)?
        RHI\s*:\s*(?P<rhi>D3D12|DX12|Direct3D\s*12|DirectX\s*12|D3D11|DX11|Direct3D\s*11|DirectX\s*11|Vulkan)\b
    )
    | \b(?P<cat>LogD3D12RHI|LogD3D11RHI|LogVulkanRHI)\s*:
    """
)

#: How much of a game log to scan for startup renderer lines (always near the top, #2284).
_LOG_READ_BYTES = 65_536
#: Slack for coarse filesystem mtime granularity when filtering logs written during this run.
_MTIME_SLACK_SECONDS = 1.0


def _normalise_api_token(token: str) -> str | None:
    compact = re.sub(r"\s+", "", token).lower()
    if "12" in compact:
        return "dx12"
    if "11" in compact:
        return "dx11"
    if "vulkan" in compact:
        return "vulkan"
    return None


def api_from_renderer(label: str | None) -> str | None:
    """Map a :func:`graphics.classify_maps` label to a Graphics API id, or ``None`` (#2284)."""
    if not label:
        return None
    return _RENDERER_TO_API.get(label)


def parse_unity_log(text: str) -> str | None:
    """Parse a Unity ``Player.log`` snippet into a Graphics API id, or ``None`` (#2284)."""
    found: str | None = None
    for match in _UNITY_API_RE.finditer(text):
        token = match.group("ver") or match.group("sys") or match.group("vk")
        if token:
            if "vulkan" in token.lower() or "colorspace" in token.lower():
                found = "vulkan"
            else:
                found = _normalise_api_token(token)
    return found


def parse_unreal_log(text: str) -> str | None:
    """Parse an Unreal ``Saved/Logs/*.log`` snippet into a Graphics API id, or ``None`` (#2284)."""
    found: str | None = None
    for match in _UNREAL_API_RE.finditer(text):
        token = match.group("rhi") or match.group("cat")
        if token:
            found = _normalise_api_token(token)
    return found


def parse_game_log(text: str) -> str | None:
    """Parse a game log with the Unity then Unreal parsers, or ``None`` when unsure (#2284)."""
    return parse_unity_log(text) or parse_unreal_log(text)


def observe_from_game_logs(
    install: Path | None,
    prefix: Path | None,
    *,
    since: float | None = None,
) -> str | None:
    """Read the graphics API from the newest game log written during this run (#2284).

    Uses :func:`gamelogs.find` so no per-game log paths are hardcoded. Never raises when folders
    or files are missing or unreadable.
    """
    if install is None and prefix is None:
        return None
    try:
        logs = gamelogs.find(install, prefix)
    except Exception:  # noqa: BLE001 - observation must never break a launch
        return None
    cutoff = None if since is None else since - _MTIME_SLACK_SECONDS
    for item in logs:
        if cutoff is not None and item.mtime < cutoff:
            continue
        try:
            with item.path.open("r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(_LOG_READ_BYTES)
        except OSError:
            continue
        api = parse_game_log(head)
        if api is not None:
            return api
    return None


def observe_api(
    renderer_label: str | None,
    *,
    install: Path | None = None,
    prefix: Path | None = None,
    since: float | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(api_id, source)`` from game logs or ``/proc`` maps, or ``(None, None)`` (#2284)."""
    # Prefer the game's own log when it wrote one this run: maps can misread native Vulkan or a
    # game that probed D3D12 before falling back to D3D11.
    from_log = observe_from_game_logs(install, prefix, since=since)
    if from_log is not None:
        return from_log, "game log"
    from_maps = api_from_renderer(renderer_label)
    if from_maps is not None:
        return from_maps, "maps"
    return None, None


def format_observed(
    chosen: str,
    observed: str | None,
    source: str | None = None,
) -> str:
    """Format the run log line pairing the chosen and observed Graphics API (#2284)."""
    if source == "maps":
        source = "maps, guess from loaded modules"
    if observed and source:
        return f"graphics_api: chosen {chosen}, observed {observed} ({source})"
    if observed:
        return f"graphics_api: chosen {chosen}, observed {observed}"
    return f"graphics_api: chosen {chosen}, observed unknown"


__all__ = [
    "AUTOMATIC",
    "ON_PAGE",
    "REMOVED",
    "TABLE",
    "api_from_renderer",
    "choices",
    "describe_launch",
    "flags",
    "format_observed",
    "help_text",
    "known_flags",
    "observe_api",
    "observe_from_game_logs",
    "override_choice",
    "page_choices",
    "parse_game_log",
    "parse_unity_log",
    "parse_unreal_log",
    "removed_note",
]


class LaunchEvidence:
    """Only explicit choices with evidence from this run can trigger a notice (#2284)."""

    def __init__(self, profile):
        from . import launchargs
        from .config import profile_value

        kind = profile.get("backend", "")
        value = profile_value(profile, "graphics_api")
        args = launchargs.parse(profile_value(profile, "launch_args"))
        self.choice = value if (
            value != AUTOMATIC and flags(kind, value) and not override_choice(kind, args)
        ) else None
        self.frame = self.logged = None
        self.window = self.fatal = self.crashed = False

    def feed(self, event):
        if not self.choice:
            return
        if event.kind == "window_seen":
            self.window = True
        if event.kind != "log":
            return
        from .launch_window import is_first_frame

        line = event.message
        if event.data.get("api_source") == "game log":
            self.logged = event.data.get("observed_api")
        if not self.frame and is_first_frame(line):
            self.frame = "dx11" if "Presenter:" in line else "dx12"
        lower = line.lower()
        if any(word in lower for word in (
            "vk_error_device_lost", "dxgi_error_device_removed", "dxgi_error_device_hung",
            "failed to create vulkan device", "vkcreatedevice failed",
        )):
            self.fatal = True
        if "unhandled exception:" in lower or "fatal error!" in lower:
            self.crashed = True

    def notice(self, code, stopped):
        if not self.choice or stopped:
            return ""
        if code and (self.fatal or (self.crashed and not self.frame and not self.window)):
            return f"The game failed to start with {self.choice}."
        observed = self.logged or self.frame
        if observed and observed != self.choice and (self.logged or self.choice != "vulkan"):
            return f"The game fell back to {observed} instead of {self.choice}."
        return ""
