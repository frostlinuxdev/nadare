# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game Performance overlay (MangoHud) setting and launch environment (#1848).

MangoHud is an implicit Vulkan layer: inside Proton, DXVK and VKD3D render
through Vulkan, so setting ``MANGOHUD=1`` (and ``MANGOHUD_CONFIG``) in the
game's environment activates the overlay without wrapping the command line in
``mangohud``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .backends import Option
from .config import profile_value

#: Profile key for the per-game overlay choice. Distinct from the legacy
#: boolean ``mangohud`` key that older betas wrote to CZN profiles.
KEY = "performance_overlay"
OFF = "off"

CHOICES: tuple[tuple[str, str], ...] = (
    ("Off", OFF),
    ("FPS", "fps"),
    ("FPS and frame time", "fps_frametime"),
    ("Full", "full"),
)

PRESETS: dict[str, str] = {
    "fps": "fps_only,position=top-left",
    "fps_frametime": "fps,frametime,frame_timing,position=top-left",
    "full": "fps,frametime,frame_timing,gpu_stats,cpu_stats,ram,vram,position=top-left",
}

LABELS: dict[str, str] = {value: label for label, value in CHOICES}

NOT_INSTALLED_MESSAGE = "MangoHud is not installed, so the overlay is off"

HELP = (
    "Shows an FPS and performance overlay on screen. Needs MangoHud installed "
    "(in the Flatpak, the org.freedesktop.Platform.VulkanLayer.MangoHud extension). "
    "Works only when the game renders through Vulkan (DXVK or VKD3D), not with "
    "WineD3D/OpenGL."
)

#: The per-game setting, shown on every Wine/Proton game backend (#1848).
OPTION = Option(
    KEY,
    "Performance overlay (MangoHud)",
    "choice",
    HELP,
    default=OFF,
    choices=CHOICES,
)

_FLATPAK_VULKAN_EXTENSIONS = Path("/usr/lib/extensions/vulkan")


def choice(profile: Mapping[str, Any] | None) -> str:
    """The profile's overlay choice, clamped to a known preset or ``off``."""
    if not profile:
        return OFF
    raw = profile_value(profile, KEY, OFF)
    value = str(raw or OFF).strip().lower()
    return value if value in PRESETS else OFF


def default_layer_roots(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Folders where Vulkan implicit layer manifests live (host and Flatpak)."""
    source = os.environ if environ is None else environ
    roots: list[Path] = [
        Path("/usr/share/vulkan/implicit_layer.d"),
        Path("/etc/vulkan/implicit_layer.d"),
    ]
    xdg_data = (source.get("XDG_DATA_HOME") or "").strip()
    if xdg_data:
        roots.append(Path(xdg_data).expanduser() / "vulkan" / "implicit_layer.d")
    home = (source.get("HOME") or "").strip()
    home_path = Path(home).expanduser() if home else Path.home()
    local_share = home_path / ".local" / "share" / "vulkan" / "implicit_layer.d"
    if local_share not in roots:
        roots.append(local_share)
    # The Vulkan loader reads the shared data folders too: a MangoHud built from source sits in
    # /usr/local, and NixOS names its folders only in this variable.
    for base in (source.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        shared = Path(base) / "vulkan" / "implicit_layer.d"
        if base.startswith("/") and shared not in roots:
            roots.append(shared)
    try:
        if _FLATPAK_VULKAN_EXTENSIONS.is_dir():
            for child in sorted(_FLATPAK_VULKAN_EXTENSIONS.iterdir()):
                candidate = child / "share" / "vulkan" / "implicit_layer.d"
                if candidate not in roots:
                    roots.append(candidate)
    except OSError:
        pass
    return tuple(roots)


def find_layer_manifest(
    roots: Iterable[Path] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the first ``MangoHud*.json`` Vulkan layer manifest found, else ``None``."""
    search = default_layer_roots(environ) if roots is None else roots
    for folder in search:
        try:
            if not folder.is_dir():
                continue
            for entry in sorted(folder.glob("MangoHud*.json")):
                if entry.is_file():
                    return entry
        except OSError:
            continue
    return None


def user_config_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """Return the user's ``MangoHud.conf`` when present, else ``None``."""
    source = os.environ if environ is None else environ
    candidates: list[Path] = []
    xdg_config = (source.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_config:
        candidates.append(Path(xdg_config).expanduser() / "MangoHud" / "MangoHud.conf")
    home = (source.get("HOME") or "").strip()
    home_path = Path(home).expanduser() if home else Path.home()
    fallback = home_path / ".config" / "MangoHud" / "MangoHud.conf"
    if fallback not in candidates:
        candidates.append(fallback)
    for path in candidates:
        if path.is_file():
            return path
    return None


def apply_env(
    env: dict[str, str],
    ctx: Any,
    *,
    report: Callable[[str], None] | None = None,
    layer_roots: Iterable[Path] | None = None,
    config_env: Mapping[str, str] | None = None,
) -> None:
    """Add ``MANGOHUD``/``MANGOHUD_CONFIG`` to ``env`` for the profile's overlay choice (#1848).

    Host variables already in ``env`` and profile ``extra_env`` entries always win.
    When the user has their own ``MangoHud.conf`` or named a config file, only
    ``MANGOHUD=1`` is set so their file applies. When no MangoHud Vulkan layer manifest is
    found, nothing is added and one launch-log line is written.
    """
    profile = getattr(ctx, "profile", None) or {}
    selected = choice(profile)
    if selected == OFF:
        return

    profile_env = profile_value(profile, "extra_env")
    extra_map = profile_env if isinstance(profile_env, Mapping) else {}

    # Host or profile MANGOHUD (e.g. MANGOHUD=0) wins over this setting.
    if env.get("MANGOHUD") or str(extra_map.get("MANGOHUD") or ""):
        return

    if find_layer_manifest(layer_roots, environ=config_env) is None:
        if report is not None:
            report(NOT_INSTALLED_MESSAGE)
        return

    env["MANGOHUD"] = "1"
    label = LABELS[selected]

    # Host or profile MANGOHUD_CONFIG wins over our preset.
    if env.get("MANGOHUD_CONFIG") or str(extra_map.get("MANGOHUD_CONFIG") or ""):
        if report is not None:
            report(f"overlay: MangoHud ({label}; using MANGOHUD_CONFIG from environment)")
        return

    # MangoHud reads no file once MANGOHUD_CONFIG is set, so a file named by the host or the
    # profile would be ignored.
    if env.get("MANGOHUD_CONFIGFILE") or str(extra_map.get("MANGOHUD_CONFIGFILE") or ""):
        if report is not None:
            report(f"overlay: MangoHud ({label}; using MANGOHUD_CONFIGFILE from environment)")
        return

    user_cfg = user_config_file(config_env)
    if user_cfg is not None:
        if report is not None:
            report(f"overlay: MangoHud ({label}; found {user_cfg})")
        return

    env["MANGOHUD_CONFIG"] = PRESETS[selected]
    if report is not None:
        report(f"overlay: MangoHud ({label})")


__all__ = [
    "CHOICES",
    "HELP",
    "KEY",
    "LABELS",
    "NOT_INSTALLED_MESSAGE",
    "OFF",
    "OPTION",
    "PRESETS",
    "apply_env",
    "choice",
    "default_layer_roots",
    "find_layer_manifest",
    "user_config_file",
]


def overlay_snapshot(relative: str, requested: str) -> tuple[Path, bytes] | None:
    """Only copy known overlay files. Never bind the host path after checking it."""
    import stat

    roots = [Path.home() / ".config"]
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        roots.insert(0, Path(xdg))
    for root in roots:
        path = root / relative
        if not root.is_absolute() or ".." in root.parts or (requested and requested != str(path)):
            continue
        # Open each component relative to its pinned parent, including the XDG root.
        try:
            fd = os.open("/", os.O_DIRECTORY)
            try:
                for part in path.parts[1:-1]:
                    child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = child
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as handle:
                    meta = os.fstat(handle.fileno())
                    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                        continue
                    data = handle.read(1024 * 1024 + 1)
                    if len(data) <= 1024 * 1024:
                        return path, data
            finally:
                os.close(fd)
        except OSError:
            continue
    return None
