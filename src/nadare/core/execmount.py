# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Refuse a game folder on a drive mounted ``noexec`` (#1861, 2026-11-26).

On such a drive Wine cannot map the game's ``.exe`` and ``.dll`` files, so the game dies at
once with an access violation; the player saw only "exit code 5". The fstab ``user`` and
``users`` options switch ``noexec`` on without it being written, which is how drives end up
like this. The check is one ``statvfs`` per folder, so it runs before every install and Play.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .backends import BackendError
from .diskspace import _existing, mount_point


def noexec_mount(path: str | os.PathLike[str]) -> str | None:
    """The mount point when the drive holding ``path`` is mounted noexec, else ``None``.

    A folder that does not exist yet is judged by its nearest existing parent; a drive that
    cannot be read is never blamed (the install or launch reports its own error).
    """
    try:
        candidate = _existing(path)
        if not os.statvfs(candidate).f_flag & os.ST_NOEXEC:
            return None
        return mount_point(candidate)
    except (OSError, ValueError):
        return None


def message(mount: str) -> str:
    return (
        f"Games can't run from {mount}: that drive is mounted with noexec, which stops "
        "programs starting from it. In the drive's /etc/fstab line remove noexec, or put "
        "exec after user or users (those turn noexec on), remount the drive, and try again. "
        "Or choose a folder on another drive."
    )


def check(path: str | os.PathLike[str]) -> None:
    """Raise :class:`BackendError` when games cannot run from ``path``."""
    mount = noexec_mount(path)
    if mount is not None:
        raise BackendError(message(mount))


def _folder(backend: Any, name: str) -> Path | None:
    getter = getattr(backend, name, None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception:  # noqa: BLE001 - a folder that cannot be told never blocks Play
        return None
    return Path(value) if isinstance(value, (str, os.PathLike)) else None


def guard_install(backend: Any) -> None:
    """Refuse an install or update into a folder games cannot run from."""
    folder = _folder(backend, "install_dir")
    if folder is not None:
        check(folder)


def guard_launch(backend: Any) -> None:
    """Refuse Play when the game's install folder, Wine prefix or runner is on a noexec drive."""
    for name in ("install_dir", "prefix"):
        folder = _folder(backend, name)
        if folder is not None:
            check(folder)
    for folder in _extra_folders(backend):
        check(folder)
    for folder in _runner_folders(backend):
        check(folder)


def _runner_folders(backend: Any) -> tuple[Path, ...]:
    """The folders the game's Wine or Proton runs from (audit 11-30 P05 F4, P06 F6, #2015).

    Reads the profile through :func:`runners.profile_runner_value` so the mount check agrees with
    the runner a launch actually picks (#2266). A runner given by path is judged by that path;
    one given by name, or not installed yet, by the managed runners folder it lives in or will be
    downloaded to. A game using its own ``wine_binary`` or a non-Proton-default backend with no
    runner set is never blamed for that folder.
    """
    from . import paths, runners  # runners imports much of core; keep this module light
    from .config import profile_value

    profile = getattr(getattr(backend, "ctx", None), "profile", None)
    if not isinstance(profile, dict):
        return ()
    folders: list[Path] = []
    wine_text = str(profile_value(profile, "wine_binary") or "").strip()
    value = runners.profile_runner_value(profile)
    if value.lower() in ("wine", "system", "none"):
        value = ""
    if not value and not wine_text:
        kind = profile.get("backend") or getattr(backend, "kind", None)
        if (
            kind in runners.PROTON_DEFAULT_BACKENDS
            or runners.dropped_steam_runner(profile) is not None
        ):
            value = runners.DEFAULT_FAMILY
    if value:
        try:
            resolved = runners.resolve_runner(value)
        except Exception:  # noqa: BLE001 - a runner that cannot be found is the launch's error
            resolved = None
        folders.append(Path(resolved) if resolved is not None else paths.runners_dir())
    wine = Path(os.path.expanduser(wine_text))
    if wine.is_absolute():  # a bare "wine" is found on PATH, not in a folder named here
        folders.append(wine.parent)
    return tuple(folders)


def _extra_folders(backend: Any) -> tuple[Path, ...]:
    """A hand-added Wine game's exe folder and prefix (``exec_folders``), if it has them."""
    getter = getattr(backend, "exec_folders", None)
    if not callable(getter):
        return ()
    try:
        folders = getter()
    except Exception:  # noqa: BLE001 - a folder that cannot be told never blocks Play
        return ()
    return tuple(Path(f) for f in folders if isinstance(f, (str, os.PathLike)))


__all__ = ["check", "guard_install", "guard_launch", "message", "noexec_mount"]
