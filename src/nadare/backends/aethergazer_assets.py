# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Aether Gazer's own hot-update asset list, and the bundles it says are damaged (#2082).

The publisher's launcher ("Repair Game Assets") asks ``get_game_hot_update_version`` for
the current ``assethash_*.bytes`` list, hashes ``StreamingAssets/Windows/**/*.ys`` and
deletes the bundles whose MD5 is not in the list, so the game downloads them again at its
next start. This module does the same for Nadare's Repair, with these limits:

* only the game's own ``StreamingAssets/Windows`` folder is read, and no link is followed;
* only regular ``.ys`` files the list names by a safe relative path are deleted;
* a bundle the list does not name is left alone (the player may have put it there).
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from ..core import directdl
from ..core.events import Cancel
from ..core.sources import (
    Fetch,
    NoAnswer,
    host_fetch,
    patch_list_fetch,
    ungzip,
)

log = logging.getLogger(__name__)

#: The launcher's hot-update reply: version, the asset list's file name, its CDN hosts.
API_URL = (
    "https://us-api.yongshigame.com/game-website-server/pass/sdk/"
    "get_game_hot_update_version?gameId=1"
)
#: The game's hot-update folder, relative to the install folder (what the launcher walks).
FOLDER: tuple[str, ...] = ("AetherGazer_Data", "StreamingAssets", "Windows")
#: Only these files are hot-update bundles the list may name.
SUFFIX = ".ys"
#: An MD5 as the list writes it (lower or upper case).
_MD5 = re.compile(r"[0-9A-Fa-f]{32}")


@dataclass(frozen=True)
class Report:
    """What one asset pass found: bundles the list names that are installed, and removed."""

    checked: int = 0
    removed: int = 0


def asset_hashes(fetch: Fetch | None = None) -> dict[str, str]:
    """The ``.ys`` bundles the game's current asset list names, as relative path -> MD5.

    The reply names the list's file and one or more CDN folders (semicolon-separated); the
    first host that answers is used, as the launcher does. Raises
    :class:`~nadare.core.directdl.DirectError` when the reply, the hosts or the list cannot
    be read, so a caller can leave the install as it is.
    """
    # Several MB of rows (like a patch list), so the larger read cap applies.
    fetch = fetch or patch_list_fetch
    info = _document(ungzip(fetch(API_URL, None)), "hot update response")
    if str(info.get("errorCode")) != "0":
        raise directdl.DirectError("hot update API returned an error")
    data = info.get("data")
    if not isinstance(data, dict):
        raise directdl.DirectError("hot update response has no data")
    name = data.get("assethash")
    if not isinstance(name, str) or not name:
        raise directdl.DirectError("hot update response names no asset list")
    try:
        asset_name = directdl.safe_relative_path(name)
    except directdl.DirectError as exc:
        raise directdl.DirectError("hot update response names an unsafe asset list") from exc

    urls: list[str] = []
    for root in str(data.get("downloadUrl") or "").split(";"):
        root = root.strip().rstrip("/")
        if not root:
            continue
        try:
            urls.append(f"{directdl.require_https(root)}/{quote(asset_name, safe='/')}")
        except directdl.DirectError:
            continue  # an unusable host never gets a request; the other one may work
    if not urls:
        raise directdl.DirectError("hot update response names no asset list host")

    errors: list[directdl.DirectError] = []
    for url in urls:
        try:
            raw = host_fetch(fetch, url)
        except NoAnswer as exc:
            errors.append(exc.error)
            continue
        return _parse_list(_document(ungzip(raw), "asset list"))
    # No host answered: the first failure, as a single-host read would report it.
    raise errors[0]


def repair_bundles(
    install_dir: Path | str,
    fetch: Fetch | None = None,
    *,
    cancel: Cancel | None = None,
) -> Report:
    """Delete the installed bundles whose MD5 the game's asset list does not carry.

    ``install_dir`` is the game folder (the one holding ``AetherGazer_Data``). A bundle the
    list names with another MD5 was replaced or corrupted, so the game downloads it again;
    a bundle the list does not name is never touched. Link files and link folders are
    skipped, so nothing outside the game's own folder is read or removed.
    """
    expected = asset_hashes(fetch)
    top = _open_assets_folder(Path(install_dir))
    if top is None:
        return Report()

    checked = removed = 0
    try:
        for directory, name, relative in _files(top, ""):
            if cancel is not None:
                cancel.raise_if_cancelled()
            digest = expected.get(relative)
            if digest is None:
                continue
            checked += 1
            try:
                actual = _md5_at(directory, name)
                if actual is None or actual == digest:
                    continue  # no longer a regular file: not ours to judge, or it matches
                os.unlink(name, dir_fd=directory)
            except OSError as exc:
                # Unreadable or not removable: not proven damaged, and not removed.
                log.debug("aethergazer: could not check %s: %s", relative, exc)
                continue
            removed += 1
    finally:
        os.close(top)
    return Report(checked=checked, removed=removed)


def _document(raw: bytes, what: str) -> dict:
    """``raw`` as a JSON object; a body that is not one is a :class:`DirectError`."""
    try:
        body = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise directdl.DirectError(f"invalid {what}") from exc
    if not isinstance(body, dict):
        raise directdl.DirectError(f"invalid {what}")
    return body


def _parse_list(body: dict) -> dict[str, str]:
    """``assetHashList`` rows (``name|md5|size``) as relative path -> lower-case MD5.

    Rows that name something other than a safe relative ``.ys`` path, or carry no MD5, are
    skipped: the list is data from the network and can only ever narrow what may be deleted.
    """
    rows = body.get("assetHashList")
    if not isinstance(rows, list):
        raise directdl.DirectError("asset list has no assetHashList")
    out: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, str):
            continue
        parts = row.split("|")
        if len(parts) < 2 or not _MD5.fullmatch(parts[1]):
            continue
        try:
            name = directdl.safe_relative_path(parts[0])
        except directdl.DirectError:
            continue
        if not name.lower().endswith(SUFFIX):
            continue
        out[name] = parts[1].lower()
    if not out:
        raise directdl.DirectError("asset list names no bundles")
    return out


#: Opens a folder only if it is a real folder, never through a link (#2082 review: a folder
#: swapped for a link after a check must not lead the pass outside the game).
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
#: Opens a bundle only if it is not a link, and never waits on a FIFO put in its place.
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _open_assets_folder(install_dir: Path) -> int | None:
    """A descriptor of the game's hot-update folder, or ``None`` when it is absent or a link.

    The install folder itself may be reached through a link (a game moved to another drive);
    every folder from there down is opened without following one, so a replaced
    ``StreamingAssets`` or ``Windows`` cannot point the pass anywhere else.
    """
    try:
        fd = os.open(install_dir, _DIR_FLAGS & ~os.O_NOFOLLOW)
    except OSError:
        return None
    for part in FOLDER:
        try:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):  # a link or a file in its place
                log.warning("aethergazer: %s is not a folder; the asset check was skipped", part)
            else:
                log.debug("aethergazer: no %s folder: %s", part, exc)
            os.close(fd)
            return None
        os.close(fd)
        fd = child
    return fd


def _files(directory: int, prefix: str) -> Iterator[tuple[int, str, str]]:
    """``(folder descriptor, name, relative path)`` of every regular file below ``directory``.

    Links are neither followed nor yielded; each subfolder is opened relative to its parent's
    descriptor without following a link, so the walk stays inside the folder it started in.
    """
    try:
        with os.scandir(directory) as scan:
            entries = list(scan)
    except OSError as exc:
        log.debug("aethergazer: cannot list %s: %s", prefix or ".", exc)
        return
    folders: list[str] = []
    for entry in entries:
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                folders.append(entry.name)
            elif entry.is_file(follow_symlinks=False):
                yield directory, entry.name, prefix + entry.name
        except OSError:
            continue
    for name in folders:
        try:
            child = os.open(name, _DIR_FLAGS, dir_fd=directory)
        except OSError as exc:  # gone, or a link put in its place since the listing
            log.debug("aethergazer: skipped folder %s%s: %s", prefix, name, exc)
            continue
        try:
            yield from _files(child, f"{prefix}{name}/")
        finally:
            os.close(child)


def _md5_at(directory: int, name: str) -> str | None:
    """The MD5 of ``name`` in ``directory``, or ``None`` when it is no longer a regular file."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):  # a link, or a FIFO with no writer
            return None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        digest = hashlib.md5()  # noqa: S324 - the publisher's own checksum
        while block := os.read(fd, 1 << 20):
            digest.update(block)
        return digest.hexdigest()
    finally:
        os.close(fd)
