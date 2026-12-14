# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Host variables games may inherit. Backend and user settings are added afterwards.

Profiles can opt in to individual host names with ``pass_env: ["http_proxy"]``;
``extra_env`` sets explicit values. Neither accepts patterns. The same keys work
inside a profile's ``extra`` mapping. Loader variables are deliberately absent:
only an explicit launch setting may supply them, with two exceptions in ``LD_PRELOAD``
(#2046): Steam's overlay library, for a launch Steam started, and gamemode's library.

A launch Steam started (a Steam shortcut to Nadare) also keeps Steam's own game variables:
without them and the overlay, Steam Input does not apply the game's controller layout.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .config import profile_value

log = logging.getLogger(__name__)

NAMES = frozenset(
    """
DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR XDG_SESSION_TYPE
XDG_CURRENT_DESKTOP DESKTOP_SESSION LANG LANGUAGE LOCPATH TZ HOME USER LOGNAME SHELL PATH
DBUS_SESSION_BUS_ADDRESS AUDIODEV ALSA_CONFIG_PATH ALSA_CONFIG_DIR ALSOFT_DRIVERS
OSS_AUDIODEV ALSA_CARD ALSA_PCM_CARD ALSA_PCM_DEVICE ALSA_PCM_SUBDEVICE
ALSA_MIXER_CARD ALSA_MIXER_DEVICE JACK_DEFAULT_SERVER JACK_SERVER JACK_NO_START_SERVER
XMODIFIERS GTK_IM_MODULE QT_IM_MODULE GDK_BACKEND QT_QPA_PLATFORM
DRI_PRIME mesa_glthread __GL_THREADED_OPTIMIZATIONS __GL_SYNC_TO_VBLANK
__GL_SHADER_DISK_CACHE __GL_SHADER_DISK_CACHE_PATH __GL_SHADER_DISK_CACHE_SIZE
__GL_SHADER_DISK_CACHE_SKIP_CLEANUP
__GL_GSYNC_ALLOWED __GL_VRR_ALLOWED __GL_YIELD
SteamAppId SteamGameId GAMEID STORE ENABLE_VKBASALT FLATPAK_ID NADARE_FLATPAK
container WAYLANDDRV_PRIMARY_MONITOR NADARE_WINEBUS_SDL
ENABLE_GAMESCOPE_WSI EGL_PLATFORM OBS_VKCAPTURE GAMEMODERUNEXEC GDK_SCALE GDK_DPI_SCALE
QT_SCALE_FACTOR QT_AUTO_SCREEN_SCALE_FACTOR QT_SCREEN_SCALE_FACTORS QT_ENABLE_HIGHDPI_SCALING
TERM TMPDIR XDG_SESSION_DESKTOP XDG_SESSION_CLASS XDG_SESSION_ID XDG_SEAT XDG_VTNR SteamDeck SteamOS
APPIMAGE_EXTRACT_AND_RUN
""".split()
)
PREFIXES = (
    "XCURSOR_",
    "GAMESCOPE_",
    "LIBGL_",
    "GALLIUM_",
    "__EGL_",
    "GBM_",
    "ENABLE_VK_LAYER_",
    "DISABLE_VK_LAYER_",
    "DISABLE_LAYER_",
    "LC_",
    "XKB_DEFAULT_",
    "PULSE_",
    "PIPEWIRE_",
    "SDL_",
    "__GLX_",
    "__NV_",
    "__VK_",
    "VK_",
    "MESA_",
    "RADV_",
    "AMD_",
    "NVIDIA",
    "DXVK_",
    "VKD3D_",
    "PROTON_",
    "WINE",
    "STEAM_",
    "UMU_",
    "PRESSURE_VESSEL_",
    "MANGOHUD",
)

#: Steam's variables for the game it starts (#2046). Not the account names (``SteamUser``,
#: ``SteamAppUser``) nor the client pipe (``Steam3Master``).
STEAM_GAME_NAMES = frozenset(
    """
SteamClientLaunch SteamEnv SteamOverlayGameId SteamVirtualGamepadInfo
SteamVirtualGamepadInfo_Proton SteamGenericControllers SteamNoOverlayUI SteamNoOverlayUIDrawing
SteamDisableOverlayDPIScaling
""".split()
)
#: Remote Play's variables (``SteamStreaming``, ``SteamStreamingInput``, ...).
STEAM_GAME_PREFIXES = ("SteamStreaming",)

_OVERLAY = "gameoverlayrenderer.so"
_GAMEMODE = ("libgamemodeauto.so", "libgamemodeauto.so.0")
_SYSTEM_LIB_ROOTS = ("/usr/", "/lib/", "/lib64/", "/lib32/")


def steam_started(base: Mapping[str, str]) -> bool:
    """Whether Steam started this process tree (Steam's reaper sets these for a launch)."""
    return base.get("SteamClientLaunch") == "1" or bool(base.get("SteamGameId", "").strip())


def _is_steam_overlay(entry: str) -> bool:
    """Steam's overlay library, in a Steam folder (one holding ``steamapps``)."""
    if not entry.startswith("/") or os.path.normpath(entry) != entry:
        return False
    if os.path.basename(entry) != _OVERLAY:
        return False
    root = os.path.dirname(os.path.dirname(entry))
    return os.path.isdir(os.path.join(root, "steamapps"))


def steam_overlay_files(env: Mapping[str, str]) -> list[Path]:
    """Only Steam's regular overlay libraries, never their parent or a symlink target."""
    if not steam_started(env):
        return []
    return [
        Path(entry)
        for entry in env.get("LD_PRELOAD", "").split(":")
        if _is_steam_overlay(entry) and not os.path.islink(entry) and os.path.isfile(entry)
    ]


def _is_gamemode(entry: str) -> bool:
    """gamemode's library, by bare name (as ``gamemoderun`` sets it) or from a system folder."""
    if os.path.basename(entry) not in _GAMEMODE:
        return False
    if "/" not in entry:
        return True
    return os.path.normpath(entry) == entry and entry.startswith(_SYSTEM_LIB_ROOTS)


def preload(value: str, *, steam: bool) -> str:
    """The ``LD_PRELOAD`` entries a game may inherit, ``:``-joined; empty when none."""
    kept = [
        entry
        for entry in value.replace(" ", ":").split(":")
        if entry and (_is_gamemode(entry) or (steam and _is_steam_overlay(entry)))
    ]
    return ":".join(dict.fromkeys(kept))


def pass_names(profile: Mapping[str, Any] | None) -> set[str]:
    """Only a list of exact host variable names opts in to inheritance."""
    value = profile_value(profile or {}, "pass_env")
    return {name for name in value if isinstance(name, str)} if isinstance(value, list) else set()


def explicit_names(profile: Mapping[str, Any], extra: Mapping[str, str] | None = None) -> set[str]:
    """Names intentionally supplied by the user or the backend."""
    configured = profile_value(profile, "extra_env")
    return (
        pass_names(profile)
        | set(configured if isinstance(configured, dict) else ())
        | set(extra or ())
    )


def inherit(base: Mapping[str, str], profile: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Copy allowed host variables and log dropped names, never their values."""
    passed = pass_names(profile)
    steam = steam_started(base)
    env = {
        key: value
        for key, value in base.items()
        if key in NAMES
        or key in passed
        or key.startswith(PREFIXES)
        or (key.startswith("XDG_") and key.endswith(("_HOME", "_DIRS")))
        or (steam and (key in STEAM_GAME_NAMES or key.startswith(STEAM_GAME_PREFIXES)))
    }
    if "LD_PRELOAD" not in env and base.get("LD_PRELOAD"):
        kept = preload(base["LD_PRELOAD"], steam=steam)
        if kept:
            env["LD_PRELOAD"] = kept
    dropped = tuple(sorted(base.keys() - env.keys()))
    log.debug(
        "Launch environment dropped names: %s",
        ", ".join(dropped),
        extra={"dropped_env_names": dropped},
    )
    return env
