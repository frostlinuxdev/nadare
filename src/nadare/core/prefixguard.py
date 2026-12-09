# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Where a Wine prefix or a game folder may not be.

One place for the rule that Add Game, Settings, the Sandbox and the prefix rebuild all need:
the top of a drive, the home folder (or a folder holding it), a personal folder such as
Documents, or a folder another game already uses is never a game's own folder. A drive is a fine
*library* to put ``Nadare/<Game>`` in; it is not the prefix itself.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import location
from .paths import real as _real

#: Folders under the home that hold the user's own files.
PERSONAL_FOLDERS = frozenset(
    {"Documents", "Downloads", "Desktop", "Pictures", "Music", "Videos", "Public", "Templates"}
)
#: Profile keys that name a folder the game owns.
_FOLDER_KEYS = ("prefix", "wineprefix", "install_dir")


def is_wine_prefix(path: str | os.PathLike[str]) -> bool:
    """True when ``path`` already looks like a Wine or Proton prefix."""
    folder = Path(path)
    return (
        (folder / "drive_c").is_dir()
        or (folder / "pfx").is_dir()
        or (folder / "system.reg").is_file()
    )


def _is_empty(path: Path) -> bool:
    try:
        return not any(path.iterdir())
    except OSError:
        return False


#: Hidden folders of the home that hold other programs' settings, keys and data.
PRIVATE_FOLDERS = frozenset(
    {".ssh", ".gnupg", ".config", ".local", ".cache", ".mozilla", ".pki", ".var", ".password-store"}
)


def place_reason(
    path: str | os.PathLike[str],
    *,
    home: str | os.PathLike[str] | None = None,
    allow_drive_top: bool = False,
) -> str:
    """The one rule for where Nadare may keep games (#1229), or ``""`` when the place is fine.

    Libraries, game folders and the Sandbox all use it. Refused: the filesystem root, the home
    folder, a folder holding it, a personal or private home folder itself (a folder inside one is
    fine), the folder where programs keep their data, and the top of a drive, which only a
    library may be (``allow_drive_top``): its games still go in ``<drive>/Nadare/<Game>``.
    """
    resolved = _real(path)
    real_home = _real(home if home is not None else Path.home())
    if resolved == Path("/"):
        return "the top of the filesystem"
    if not allow_drive_top and os.path.ismount(resolved):
        return "the top of a drive or partition (put the game in a folder inside it)"
    if resolved == real_home:
        return "your home folder"
    if resolved in real_home.parents:
        return "a folder that contains your home folder"
    if resolved.parent == real_home and resolved.name in PERSONAL_FOLDERS:
        return "one of your personal folders"
    if resolved.parent == real_home and resolved.name in PRIVATE_FOLDERS:
        return "a private folder of your home (other programs' settings and keys)"
    if resolved == real_home / ".local" / "share":
        return "the folder where your programs keep their data"
    return ""


def broad_reason(path: str | os.PathLike[str], home: str | os.PathLike[str] | None = None) -> str:
    """Why binding ``path`` into the Sandbox would undo hiding ``home``, or ``""``."""
    return place_reason(path, home=home)


def too_broad_to_bind(
    path: str | os.PathLike[str], home: str | os.PathLike[str] | None = None
) -> bool:
    """True when binding ``path`` into the Sandbox would undo hiding the home folder."""
    return bool(broad_reason(path, home))


def unsafe_reason(
    path: str | os.PathLike[str] | None,
    *,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
    own: str = "",
    as_prefix: bool = False,
) -> str:
    """Why ``path`` must not be a game's folder, or ``""`` when it may be.

    ``profiles`` and ``own`` find folders other games already use; ``as_prefix`` also refuses
    an existing folder that holds other files and is not a Wine prefix.
    """
    if not path or not str(path).strip():
        return ""
    text = str(path)
    if "\x00" in text:
        return "a path cannot contain a NUL character"
    resolved = _real(path)
    home = _real(Path.home())
    reason = place_reason(resolved, home=home)
    if reason:
        return reason
    # The one answer to "used by another game" (#1372 step 2): recorded paths, owned_dirs,
    # the game folder and its own profiles/<name> (storage reviews C3, round 2 B4).
    claim = location.overlapping(profiles or {}, path, excluding=own or None)
    if claim is not None:
        inside = claim.folder == resolved or claim.folder in resolved.parents
        if claim.source != "path" and inside:
            return f"{path} is inside the folder of another game ({claim.owner})"
        return f"{_USED_BY}{claim.title}"
    if as_prefix and resolved.exists() and not resolved.is_dir():
        return _IS_A_FILE  # a regular file can never be a Wine prefix (#1207 b078)
    if as_prefix and resolved.is_dir() and not is_wine_prefix(resolved) and not _is_empty(resolved):
        return _HOLDS_OTHER_FILES
    return ""


_HOLDS_OTHER_FILES = "a folder that holds other files and is not a Wine prefix"
_IS_A_FILE = "a file, not a folder"
_USED_BY = "already used by "


def explain(path: str | os.PathLike[str], reason: str) -> str:
    """A plain sentence for a refused ``path``, with advice that fits the reason."""
    if reason.startswith(_USED_BY):
        # A folder inside another game's folder is refused as well, so do not suggest one.
        return f"{path} is {reason}. Each game needs its own folder: pick a different one."
    if reason == _IS_A_FILE:
        return f"{path} is {reason}. Pick a folder for the Wine prefix instead."
    if reason == _HOLDS_OTHER_FILES:
        return (
            f"{path} is {reason}. Pick an empty folder (or a new one), or the game's "
            "existing Wine prefix."
        )
    return f"{path} is {reason}. Pick a folder inside it instead, for example Nadare/<game>."


def _my_uid() -> int:
    return os.getuid()


def _owner_uid(path: Path) -> int | None:
    try:
        return path.stat().st_uid
    except OSError:
        return None


def ownership_hint(path: str | os.PathLike[str]) -> str:
    """What to do about a prefix that belongs to another user (#2328)."""
    return (
        f"The Wine prefix {path} belongs to another user, so Wine refuses to use it. This "
        "usually happens after a drive is remounted or copied as root. Take it back with:\n"
        f"  sudo chown -R \"$(id -u):$(id -g)\" '{path}'\n"
        "or remount the drive so that your user owns it, then try again."
    )


def foreign_owner(prefix: str | os.PathLike[str]) -> Path | None:
    """The first of ``prefix`` and its Proton ``pfx`` that another user owns, else None.

    A folder that does not exist yet is fine: Wine creates it as the current user.
    """
    folder = Path(prefix)
    mine = _my_uid()
    for path in (folder, folder / "pfx"):
        owner = _owner_uid(path)
        if owner is not None and owner != mine:
            return path
    return None


def require_owned(prefix: str | os.PathLike[str]) -> None:
    """Raise a plain BackendError before anything runs in another user's prefix (#2328)."""
    from .backends import BackendError

    path = foreign_owner(prefix)
    if path is not None:
        raise BackendError(ownership_hint(path))
