# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Keep a prefix's ``drive_c/users`` in a shape umu can set up (#2330).

umu's prefix setup checks ``users/<user>`` and ``users/steamuser`` with ``exists()``, which
follows links: a link whose target is missing reads as absent, umu then tries to create it,
fails with FileExistsError and stops before the program starts. A dangling link holds no files,
so removing it lets umu build its usual layout (``steamuser`` a folder, ``<user>`` a link to it).
Real folders and links that resolve are never touched, and neither is a link into a drive that
is only unplugged: removing it would start the game with empty saves (#2362).
"""

from __future__ import annotations

import logging
import os
import pwd
from pathlib import Path

log = logging.getLogger(__name__)


def _user_name() -> str | None:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return None


def _on_a_drive_that_is_away(link: Path) -> bool:
    from . import storage  # storage imports the backends module, which needs the config

    real = Path(os.path.realpath(link))
    if len(real.parts) < 2 or not os.path.lexists(Path(real.parts[0], real.parts[1])):
        return False  # a path from another machine (``/gone/...``): not a drive here
    try:
        if storage.check_path(real, for_removal=True) is not None:
            return True
        return storage._drive_looks_gone(real)
    except Exception:  # noqa: BLE001 - unsure: keep the link, umu reports the problem
        return True


def _dangling_links(prefix: str | os.PathLike[str]) -> list[tuple[Path, str]]:
    users = Path(prefix) / "pfx" / "drive_c" / "users"
    found: list[tuple[Path, str]] = []
    for name in (_user_name(), "steamuser"):
        if not name:
            continue
        link = users / name
        try:
            if link.is_symlink() and not link.exists():
                found.append((link, os.readlink(link)))
        except OSError as exc:
            log.debug("could not check %s: %s", link, exc)
    return found


def kept_links(prefix: str | os.PathLike[str]) -> list[tuple[Path, str]]:
    """Dangling users links that :func:`repair_users` keeps: their drive is not there (#2364).

    umu cannot start with one of them, so the caller names each link and its target.
    """
    return [
        (link, target)
        for link, target in _dangling_links(prefix)
        if _on_a_drive_that_is_away(link)
    ]


def repair_users(prefix: str | os.PathLike[str]) -> list[Path]:
    """Remove dangling ``<user>`` / ``steamuser`` links under the prefix's users folder.

    ``prefix`` is the folder umu gets as WINEPREFIX; umu works in its ``pfx`` (a folder, or a
    link to the prefix itself). Returns the links removed. Never raises.
    """
    removed: list[Path] = []
    for link, target in _dangling_links(prefix):
        if _on_a_drive_that_is_away(link):
            log.warning("kept %s -> %s: its drive is not there (#2362)", link, target)
            continue
        try:
            link.unlink()
        except OSError as exc:
            log.debug("could not remove %s: %s", link, exc)
            continue
        log.info("removed the dangling prefix link %s -> %s (#2330)", link, target)
        removed.append(link)
    return removed


__all__ = ["kept_links", "repair_users"]
