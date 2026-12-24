# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Host variables games may inherit. Backend and user settings are added afterwards.

Outside the game Sandbox unknown names pass. Inside it only known groups pass.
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
import re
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
APPIMAGE_EXTRACT_AND_RUN SteamGamepadUI ENABLE_HDR_WSI DISABLE_GAMESCOPE_WSI
INTEL_DEBUG vk_xwayland_wait_ready SRT_URLOPEN_PREFER_STEAM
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
    "STEAM_",  # Includes STEAM_MULTIPLE_XWAYLANDS for umu in gamescope sessions.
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

# PulseAudio and X11 clients use these paths to find their authentication files.
AUTH_FILE_PATHS = frozenset({"PULSE_COOKIE", "XAUTHORITY"})

# Check credentials before broad families like STEAM_ and WINE. A bare KEY would
# also match input settings. Keep TOKENIZER_CACHE and similar ordinary words.
_SECRET = re.compile(
    r"(?:TOKEN|SECRET|PASSW(?:OR)?D|CREDENTIALS?|(?:API|ACCESS|PRIVATE|SESSION|AUTH|LOGIN)"
    r"[-_.]?KEY|COOKIE|PASSPHRASE|AUTHORIZATION|(?:^|[^A-Z])(?:AUTH|PAT|BEARER))"
    r"(?:[^A-Z]|$)"
)
_SECRET_PREFIXES = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_CLOUD_",
    "CLOUDSDK_",
    "SSH_",
    "GPG_",
    "CZN_",
    "GIT_CONFIG_",
    "GITHUB_",
    "GITLAB_",
    "BITBUCKET_",
    "CI_JOB_",
    "DOCKER_AUTH_",
)
_SECRET_NAMES = frozenset(
    """
GIT_ASKPASS GIT_SSH_COMMAND GH_PAT KUBECONFIG KRB5CCNAME KRB5_KTNAME GNUPGHOME
DATABASE_URL REDIS_URL PIP_INDEX_URL PIP_EXTRA_INDEX_URL NPM_CONFIG_REGISTRY
""".split()
)

# Packaging and helper state belongs to the launcher. The small set of deliberate
# exceptions (e.g. APPIMAGE_EXTRACT_AND_RUN and NADARE_FLATPAK) lives in NAMES.
_PROXIES = frozenset("HTTP_PROXY HTTPS_PROXY FTP_PROXY ALL_PROXY NO_PROXY SOCKS_PROXY".split())
_INTERNAL_PREFIXES = (
    "NADARE_",
    "LD_",
    "APPIMAGE",
    "_PYI_",
    "PYINSTALLER_",
    "PYTHON",
    "VIRTUAL_ENV",
    "BASH_FUNC_",
    "QT_",
    "QTWEBENGINE_",
    "QML",
    "FLATPAK_",
)
_INTERNAL_NAMES = frozenset(
    """
APPDIR ARGV0 OWD _MEIPASS _MEIPASS2 PIP_REQUIRE_VIRTUALENV PASSWORD_STORE_DIR
FONTCONFIG_FILE FONTCONFIG_PATH SSL_CERT_FILE
GI_TYPELIB_PATH GTK_PATH GTK_EXE_PREFIX GTK_DATA_PREFIX GDK_PIXBUF_MODULE_FILE
GSETTINGS_SCHEMA_DIR GIO_MODULE_DIR BASH_ENV ENV ORIG_LD_LIBRARY_PATH SYSTEM_LD_LIBRARY_PATH
SteamUser SteamAppUser Steam3Master
""".split()
)


def is_secret_name(name: str) -> bool:
    """Case-insensitive host credential indicators, including numbered variants."""
    upper = name.upper()
    return (
        upper in _SECRET_NAMES
        or upper.startswith(_SECRET_PREFIXES)
        or (upper.startswith("NADARE_") and upper.endswith("KEY"))
        or (upper != "PASSWORD_STORE_DIR" and bool(_SECRET.search(upper)))
    )


def _inherit_name(name: str, *, steam: bool, sandboxed: bool) -> bool:
    if name in AUTH_FILE_PATHS:
        return True
    if is_secret_name(name) or name.upper() in _PROXIES:
        return False
    if name in STEAM_GAME_NAMES or name.startswith(STEAM_GAME_PREFIXES):
        return steam
    if name in NAMES:
        return True
    if sandboxed:
        return name.startswith(PREFIXES) or (
            name.startswith("XDG_") and name.endswith(("_HOME", "_DIRS"))
        )
    return name not in _INTERNAL_NAMES and not name.startswith(_INTERNAL_PREFIXES)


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


def inherit(
    base: Mapping[str, str],
    profile: Mapping[str, Any] | None = None,
    *,
    sandboxed: bool = False,
) -> dict[str, str]:
    """Copy allowed host variables and log dropped names, never their values."""
    passed = pass_names(profile)
    steam = steam_started(base)
    env = {
        key: value
        for key, value in base.items()
        if key in passed or _inherit_name(key, steam=steam, sandboxed=sandboxed)
    }
    if "LD_PRELOAD" not in env and base.get("LD_PRELOAD"):
        kept = preload(base["LD_PRELOAD"], steam=steam)
        if kept:
            env["LD_PRELOAD"] = kept
    log.debug("Launch environment policy: %s", "Sandbox allow-list" if sandboxed else "denylist")
    dropped = tuple(sorted(base.keys() - env.keys()))
    log.debug(
        "Launch environment dropped names: %s",
        ", ".join(dropped),
        extra={"dropped_env_names": dropped},
    )
    return env
