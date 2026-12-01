# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Steam grid artwork for Nadare's non-Steam shortcuts (#1953).

A non-Steam shortcut only gets an icon, so Steam and Deck Game Mode show a grey capsule.
Steam picks library art up from ``userdata/<user>/config/grid`` by the shortcut's appid,
which it derives from the entry's ``Exe`` and ``AppName`` (see :func:`shortcut_appid`):

* ``<appid>p.png`` - the portrait capsule (cover)
* ``<appid>_hero.png`` - the wide hero
* ``<appid>_logo.png`` - the transparent logo
* ``<appid>.png`` - the wide header

The originals are copied, never linked: Steam may run as a Flatpak and cannot follow a
link into the host's folders. A small marker per appid records the files Nadare copied, so
a user's own grid image (a file that was already there) is never overwritten or removed.
Everything here is best effort: a missing image or an unwritable folder must never stop
the shortcut from being added.
"""

from __future__ import annotations

import json
import re
import zlib
from collections.abc import Mapping
from pathlib import Path

from . import atomicfile
from .logging import get_logger

log = get_logger("steamgrid")

#: Grid file name per art kind; ``{appid}`` and the extension are filled in.
_GRID_NAMES = {
    "cover": "{appid}p.{ext}",
    "hero": "{appid}_hero.{ext}",
    "logo": "{appid}_logo.{ext}",
    "header": "{appid}.{ext}",
}

#: Source extension -> the extension Steam expects in the grid folder.
_GRID_EXTS = {"png": "png", "jpg": "jpg", "jpeg": "jpg"}

#: Only plain names are ever read from a marker, so a tampered one cannot point outside.
_SAFE_NAME = re.compile(r"\A[A-Za-z0-9._-]+\Z")


def shortcut_appid(exe: str, app_name: str) -> int:
    """The appid Steam computes for a non-Steam shortcut.

    ``exe`` is the ``Exe`` value as written to ``shortcuts.vdf`` (already quoted) and
    ``app_name`` its ``AppName``; the high bit marks an id as non-Steam.
    """
    return zlib.crc32((str(exe) + str(app_name)).encode()) | 0x80000000


def write_grid(
    shortcuts_vdf: str | Path, appid: int, art: Mapping[str, Path | None]
) -> list[Path]:
    """Copy ``art`` next to ``shortcuts_vdf`` as this ``appid``'s grid images.

    ``art`` maps ``cover``/``hero``/``logo``/``header`` to existing images; a missing
    header uses the hero. Files are copied atomically, only PNG/JPEG sources are used and
    a target that already exists without Nadare's marker is left alone. Returns the files
    written; never raises for an unwritable folder.
    """
    grid = Path(shortcuts_vdf).parent / "grid"
    jobs = _jobs(appid, art)
    if not jobs:
        return []
    written: list[Path] = []
    try:
        grid.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.debug("cannot make the Steam grid folder %s: %s", grid, exc)
        return written
    owned = _marker_files(grid, appid)
    added = False
    for name, source in jobs:
        dest = grid / name
        if (dest.exists() or dest.is_symlink()) and dest.name not in owned:
            log.debug("Steam grid image %s is not Nadare's; left alone", dest)
            continue
        try:
            atomicfile.write(dest, source.read_bytes(), mode=0o644)
        except OSError as exc:
            log.debug("cannot write the Steam grid image %s: %s", dest, exc)
            continue
        written.append(dest)
        if dest.name not in owned:
            owned.add(dest.name)
            added = True
    if added:
        _write_marker(grid, appid, owned)
    return written


def remove_grid(shortcuts_vdf: str | Path, appid: int) -> list[Path]:
    """Remove the grid images Nadare wrote for ``appid``; others in that folder stay."""
    grid = Path(shortcuts_vdf).parent / "grid"
    removed: list[Path] = []
    for name in sorted(_marker_files(grid, appid)):
        path = grid / name
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.debug("cannot remove the Steam grid image %s: %s", path, exc)
            continue
        removed.append(path)
    marker = _marker_path(grid, appid)
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.debug("cannot remove the Steam grid marker %s: %s", marker, exc)
    return removed


def _jobs(appid: int, art: Mapping[str, Path | None]) -> list[tuple[str, Path]]:
    """``(file name, source)`` pairs for the art that can be copied, in a fixed order."""
    if not isinstance(art, Mapping):
        return []
    jobs: list[tuple[str, Path]] = []
    for kind, pattern in _GRID_NAMES.items():
        if kind == "header":
            found = _image(art.get("header")) or _image(art.get("hero"))
        else:
            found = _image(art.get(kind))
        if found is None:
            continue
        source, ext = found
        jobs.append((pattern.format(appid=appid, ext=ext), source))
    return jobs


def _image(value: object) -> tuple[Path, str] | None:
    """A usable image and its grid extension; ``None`` for a missing or unsupported one."""
    if value is None:
        return None
    try:
        path = Path(str(value)).expanduser()
    except (TypeError, ValueError):
        return None
    if not path.is_file():
        return None
    ext = _GRID_EXTS.get(path.suffix.lower().lstrip("."))
    if ext is None:
        log.debug("Steam grid art %s is not a PNG or JPEG; skipped", path)
        return None
    return path, ext


def _marker_path(grid: Path, appid: int) -> Path:
    return grid / f".nadare-{appid}.json"


def _marker_files(grid: Path, appid: int) -> set[str]:
    """Names the marker says Nadare wrote for ``appid`` (empty when unreadable)."""
    try:
        data = json.loads(_marker_path(grid, appid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    names = data.get("files") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return set()
    return {
        name
        for name in names
        if isinstance(name, str) and _SAFE_NAME.match(name) and ".." not in name
    }


def _write_marker(grid: Path, appid: int, owned: set[str]) -> None:
    try:
        atomicfile.write(
            _marker_path(grid, appid),
            json.dumps({"files": sorted(owned)}, separators=(",", ":")),
            mode=0o644,
        )
    except OSError as exc:
        log.debug("cannot write the Steam grid marker for %s: %s", appid, exc)


__all__ = ["remove_grid", "shortcut_appid", "write_grid"]
