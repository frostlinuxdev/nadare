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
link into the host's folders. A small marker per appid records the files Nadare copied and
their SHA-256, so a user's own grid image (one that was already there, or one the player set
in Steam over Nadare's since, audit 11-30 P10 F4) is never overwritten or removed.
Everything here is best effort: a missing image or an unwritable folder must never stop
the shortcut from being added.
"""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from collections.abc import Mapping
from pathlib import Path

from . import artwork, atomicfile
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

#: Sources Steam does not read; they are converted to PNG (#2282: the cover cache is WebP).
_CONVERT_EXTS = frozenset({"webp", "gif", "bmp"})

#: Only plain names are ever read from a marker, so a tampered one cannot point outside.
_SAFE_NAME = re.compile(r"\A[A-Za-z0-9._-]+\Z")


def shortcut_appid(exe: str, app_name: str) -> int:
    """The appid Steam computes for a non-Steam shortcut.

    ``exe`` is the ``Exe`` value as written to ``shortcuts.vdf`` (already quoted) and
    ``app_name`` its ``AppName``; the high bit marks an id as non-Steam.
    """
    return zlib.crc32((str(exe) + str(app_name)).encode("utf-8", "surrogateescape")) | 0x80000000


def write_grid(shortcuts_vdf: str | Path, appid: int, art: Mapping[str, Path | None]) -> list[Path]:
    """Copy ``art`` next to ``shortcuts_vdf`` as this ``appid``'s grid images.

    ``art`` maps ``cover``/``hero``/``logo``/``header`` to existing images; a missing
    header uses the hero. Files are copied atomically; a WebP/GIF/BMP source is converted to
    PNG first (Steam reads only PNG and JPEG). A target that already exists without
    Nadare's marker is left alone. Returns the files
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
    recorded = _marker(grid, appid)
    owned = {name: digest for name, digest in recorded.items() if _still_ours(grid / name, digest)}
    changed = owned != recorded
    for name, source, convert in jobs:
        dest = grid / name
        if (dest.exists() or dest.is_symlink()) and dest.name not in owned:
            log.debug("Steam grid image %s is not Nadare's; left alone", dest)
            continue
        try:
            data = source.read_bytes()
            if convert:
                png = artwork.to_png(data)
                if png is None:
                    log.debug("cannot convert Steam grid art %s to PNG; skipped", source)
                    continue
                data = png
            atomicfile.write(dest, data, mode=0o644)
        except OSError as exc:
            log.debug("cannot write the Steam grid image %s: %s", dest, exc)
            continue
        written.append(dest)
        digest = hashlib.sha256(data).hexdigest()
        if owned.get(dest.name) != digest:
            owned[dest.name] = digest
            changed = True
    if changed:
        _write_marker(grid, appid, owned)
    return written


def remove_grid(shortcuts_vdf: str | Path, appid: int) -> list[Path]:
    """Remove the grid images Nadare wrote for ``appid``; others in that folder stay."""
    grid = Path(shortcuts_vdf).parent / "grid"
    removed: list[Path] = []
    for name, digest in sorted(_marker(grid, appid).items()):
        path = grid / name
        if not _still_ours(path, digest):
            log.debug("Steam grid image %s was changed since Nadare wrote it; kept", path)
            continue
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


def _jobs(appid: int, art: Mapping[str, Path | None]) -> list[tuple[str, Path, bool]]:
    """``(file name, source, convert to PNG)`` for the usable art, in a fixed order."""
    if not isinstance(art, Mapping):
        return []
    jobs: list[tuple[str, Path, bool]] = []
    for kind, pattern in _GRID_NAMES.items():
        if kind == "header":
            found = _image(art.get("header")) or _image(art.get("hero"))
        else:
            found = _image(art.get(kind))
        if found is None:
            continue
        source, ext = found
        convert = ext not in _GRID_EXTS.values()
        jobs.append((pattern.format(appid=appid, ext="png" if convert else ext), source, convert))
    return jobs


def _image(value: object) -> tuple[Path, str] | None:
    """A usable image and its grid extension (its own for a format to convert); ``None`` for
    a missing or unsupported one."""
    if value is None:
        return None
    try:
        path = Path(str(value)).expanduser()
    except (TypeError, ValueError):
        return None
    if not path.is_file():
        return None
    suffix = path.suffix.lower().lstrip(".")
    ext = _GRID_EXTS.get(suffix) or (suffix if suffix in _CONVERT_EXTS else None)
    if ext is None:
        log.debug("Steam grid art %s is not an image Nadare can use; skipped", path)
        return None
    return path, ext


def _marker_path(grid: Path, appid: int) -> Path:
    return grid / f".nadare-{appid}.json"


def _marker(grid: Path, appid: int) -> dict[str, str | None]:
    """Names the marker says Nadare wrote for ``appid`` and their SHA-256 (empty when unreadable).

    A marker from before the hashes were recorded gives ``None``: that file is still trusted.
    """
    try:
        data = json.loads(_marker_path(grid, appid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    names = data.get("files") if isinstance(data, dict) else None
    if not isinstance(names, list):
        return {}
    hashes = data.get("sha256")
    if not isinstance(hashes, dict):
        hashes = {}
    found: dict[str, str | None] = {}
    for name in names:
        if isinstance(name, str) and _SAFE_NAME.match(name) and ".." not in name:
            digest = hashes.get(name)
            found[name] = digest if isinstance(digest, str) else None
    return found


def _still_ours(path: Path, digest: str | None) -> bool:
    """Whether ``path`` still holds what Nadare wrote (a missing file is still ours to rewrite)."""
    if digest is None:
        return True
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _write_marker(grid: Path, appid: int, owned: dict[str, str | None]) -> None:
    hashes = {name: digest for name, digest in owned.items() if digest is not None}
    try:
        atomicfile.write(
            _marker_path(grid, appid),
            json.dumps(
                {"files": sorted(owned), "sha256": hashes}, separators=(",", ":"), sort_keys=True
            ),
            mode=0o644,
        )
    except OSError as exc:
        log.debug("cannot write the Steam grid marker for %s: %s", appid, exc)


__all__ = ["remove_grid", "shortcut_appid", "write_grid"]
