# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A new place for a catalog game that has no files yet.

The install window and Settings > Change location both use this, so a picked folder means the
same in both: a library, with the game in ``<library>/Nadare/<Game>``. :func:`plan` only looks,
:func:`commit` saves.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    folderproof,
    gamefolders,
    libraries,
    location,
    pairedstorage,
    process,
    relink,
)
from .catalogspecs import PREFIX_ONLY_KINDS, game_specs

if TYPE_CHECKING:
    from . import gamefinder


@dataclass(frozen=True)
class Place:
    """Where the game would go: ``home`` in ``library``, or the ``found`` copy there."""

    library: Path
    home: Path
    found: gamefinder.Copy | None = None
    #: The drive ``library`` was on: an unplugged one leaves an empty folder on another drive.
    device: int = 0


def has_game_files(folder: Path) -> bool:
    """Whether ``folder`` holds more than Nadare's own manifest (a partial download, say)."""
    ours = {libraries.MANIFEST_NAME, libraries.MANIFEST_TMP_NAME}
    ours |= folderproof.MARKER_NAMES  # Nadare's proof markers are its own too
    return any(entry.name not in ours for entry in folder.iterdir())


def holds_files(profile: Mapping[str, Any], name: str) -> bool:
    """Whether a folder of the game has files, which only Move can keep safe (#2517 A-8)."""
    folders = list(location.game_folders(profile, name))
    for key in ("install_dir", "prefix"):
        raw = location._setting(profile, key)
        if raw:
            folders.append(Path(raw).expanduser())
    return any(folder.is_dir() and has_game_files(folder) for folder in folders)


def _in_prefix(profile: Mapping[str, Any]) -> bool:
    """Whether the game's own files live inside its Wine prefix."""
    kind = str(profile.get("backend") or "")
    return kind in PREFIX_ONLY_KINDS or kind.startswith("launcher-")


def can_change(config, name: str) -> bool:
    """Whether the install window may offer another folder for ``name``."""
    profile = config.profiles.get(name)
    if not isinstance(profile, Mapping) or not gamefolders.in_model(profile):
        return False
    if not location._setting(profile, "prefix"):
        return False  # a native game: Settings has no location for it either
    if not _in_prefix(profile) and not location._setting(profile, "install_dir"):
        return False
    try:
        relink.check_move_storage(profile)
        return not holds_files(profile, name)
    except (relink.RelinkError, OSError):
        return False


def library_for(config, name: str, picked: str | Path) -> Path:
    """The library a picked folder means, also when it is a game folder inside one."""
    profile = config.profiles[name]
    folder = Path(libraries.library_of(picked)).resolve()
    roots = [root for root in libraries.library_roots(config) if root != libraries.default_root()]
    own = libraries._game_folder(profile, name, None)
    current = libraries.library_root_for(own) if own is not None else None
    if current is not None:
        roots.append(Path(current).resolve())
    for root in roots:
        if relink.is_inside(folder, root / libraries.NADARE_DIR):
            return root
    return folder


def plan(config, name: str, picked: str | Path) -> Place:
    """Where ``name`` goes when ``picked`` is chosen; :class:`relink.RelinkError` if it cannot."""
    profile = config.profiles[name]
    title = str(profile.get("title") or name)
    library = library_for(config, name, picked)
    relink.check_move_storage(profile)
    relink.check_library_target(library)
    relink.check_place(library, library=True)
    try:
        device = library.stat().st_dev
    except OSError as exc:
        raise relink.RelinkError(
            f"{library} cannot be opened ({exc.strerror or exc}). Pick another folder."
        ) from exc
    folder = libraries.game_folder_name(title)
    # The game's own claim does not count: its library picked again is the same folder.
    others = {key: value for key, value in config.profiles.items() if key != name}
    usual = library / libraries.NADARE_DIR / folder
    if usual.is_dir() and not usual.is_symlink():
        from . import gamefinder  # only when a place is picked: start-up does not need it

        spec = next((s for s in game_specs() if s.kind == profile.get("backend")), None)
        found = gamefinder.copy_at(config, name, usual, spec)
        kept = None
        if found is not None:
            kept = found.prefix if _in_prefix(profile) else found.install_dir
        if found is not None and kept is not None and kept.is_dir():
            return Place(library, usual, found, device)
    home = relink.free_home(library, folder, others)
    who = relink._inside_other(config.profiles, name, home)
    if who:
        # Never inside another game's folder (storage review round 3, A-1).
        raise relink.RelinkError(f"{home} is inside the folder of {who}. Pick another folder.")
    return Place(library, home, None, device)


def point_at(config, name: str, place: Place) -> None:
    """Put ``place`` in the profile; the caller saves, or passes a snapshot to look ahead."""
    if place.found is not None:
        from . import gamefinder

        gamefinder.use(config, name, place.found)
        return
    profile, home = config.profiles[name], place.home
    if profile.get("install_dir") not in (None, ""):
        profile["install_dir"] = str(home / "install")
    profile["prefix"] = str(home / "prefix")
    profile["owned_dirs"] = [str(home)]
    # Nadare makes both folders new in the library, so they are its own: without
    # the record Uninstall would refuse to delete them (storage review C1).
    made = {"install_dir": home / "install", "prefix": home / "prefix"}
    trees = [k for k in ("install_dir", "prefix") if profile.get(k) not in (None, "")]
    profile["owned_trees"] = trees
    profile["owned_paths"] = {key: str(made[key].resolve()) for key in trees}
    # A split game that goes back to one folder drops the split record (#2517 A-8).
    profile.pop(pairedstorage.LAYOUT_KEY, None)
    location.refresh_record(profile, name)


def commit(config, name: str, place: Place) -> None:
    """Save ``place`` for ``name``, or leave everything as it was and raise.

    :class:`relink.RelinkError` when the game is busy or gone; ``OSError`` when saving failed.
    """
    lock = process.OperationLock(name)
    try:
        lock.acquire()  # an install in another window writes to the folders this replaces
    except process.ProfileLockError:
        raise relink.RelinkError(process.OPERATION_BUSY.format(name=name)) from None
    try:
        profile = config.profiles.get(name)
        if not isinstance(profile, dict):
            raise relink.RelinkError(f"There is no game named {name}.")
        # The window can stay open for long: a drive may be gone, or the folder taken, by now.
        now = plan(config, name, place.library)
        before = (place.home, place.found is None, place.device)
        if (now.home, now.found is None, now.device) != before:
            raise relink.RelinkError(
                f"{place.home} changed while the window was open. Pick the folder again."
            )
        if place.found is not None:
            from . import gamefinder

            gamefinder.use_and_save(config, name, place.found)
            return
        if holds_files(profile, name):
            raise relink.RelinkError(
                "The game's folder has files now. Use Change location in its Settings to move them."
            )
        backup = copy.deepcopy(profile)
        libraries_backup = copy.deepcopy(config.data.get(libraries.CONFIG_KEY))
        try:
            with config.locked():
                point_at(config, name, place)
                try:
                    libraries.add_library(config, place.library)
                except libraries.LibraryError:
                    pass
                config.save()
        except OSError:
            with config.locked():
                profile.clear()
                profile.update(backup)
                if libraries_backup is None:
                    config.data.pop(libraries.CONFIG_KEY, None)
                else:
                    config.data[libraries.CONFIG_KEY] = libraries_backup
            raise
    finally:
        lock.release()
