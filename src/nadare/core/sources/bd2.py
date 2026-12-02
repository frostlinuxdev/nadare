# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for bd2."""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any
from urllib.parse import quote

from .. import directdl, xdelta
from ..directdl import require_https
from . import Fetch, default_fetch

_GAME_URL = "https://pc.bd2.pmang.cloud/browndust2starter/games/10000001"
_GAME_TAG = "bd2"
#: A publisher version is part of a file name Nadare keeps, so only a plain name is accepted.
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,63}")
#: Most hops Nadare follows in one update; the publisher's list is a chain, not a tree.
_MAX_HOPS = 32


def _json(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (TypeError, ValueError) as exc:
        raise directdl.DirectError("bd2: response is not JSON") from exc
    if not isinstance(value, dict):
        raise directdl.DirectError("bd2: response is not an object")
    if value.get("result", 0) != 0:
        raise directdl.DirectError(f"bd2: API error {value.get('result')!r}")
    return value


def _unpacked_size(value: Any) -> int:
    """What the game files take on disk when the API says (``unziped_size``), else 0."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _size(value: Any) -> int:
    """A declared byte count, or 0 when the API's value cannot be one."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 0
    return value


def _version(value: Any) -> str | None:
    """``value`` when it is usable as a version in a file name, else ``None``."""
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        return None
    return value


def kept_archive(version: str) -> str:
    """Where the ``.tied`` archive of ``version`` is kept for the next update (#2116)."""
    name = _version(version)
    if name is None:
        raise directdl.DirectError(f"bd2: not a version: {version!r}")
    return directdl.kept_path(f"{name}.tied.dat")


def _diff(base: str, name: Any, size: Any, crc: Any) -> directdl.RemoteFile | None:
    """One hop's patch, or ``None`` when the publisher's entry cannot be used."""
    if not isinstance(name, str) or not name:
        return None
    if not _size(size):
        return None
    if not isinstance(crc, str) or not crc:
        return None
    try:
        relative = directdl.safe_relative_path(name.lstrip("/"))
        url = require_https(base.rstrip("/") + "/" + quote(relative, safe="/"))
    except directdl.DirectError:
        return None
    return directdl.RemoteFile(path=relative, url=url, size=size, crc32=crc)


def _hops(meta: dict[str, Any], base: str) -> list[tuple[str, str, str, directdl.RemoteFile]]:
    """``(version, its tied CRC, next version, patch)`` for every usable ``patchs[]`` entry."""
    patchs = meta.get("patchs")
    if not isinstance(patchs, list):
        return []
    hops: list[tuple[str, str, str, directdl.RemoteFile]] = []
    for entry in patchs:
        if not isinstance(entry, dict):
            continue
        version = _version(entry.get("version"))
        tied_crc = entry.get("tied_crc")
        info = entry.get("patch_info")
        if version is None or not isinstance(tied_crc, str) or not tied_crc:
            continue
        if not isinstance(info, dict):
            continue
        following = _version(info.get("next_version"))
        if following is None:
            continue
        diff = _diff(base, info.get("diff_file"), info.get("diff_file_size"), info.get("diff_crc"))
        if diff is None:
            continue
        hops.append((version, tied_crc, following, diff))
    return hops


def _chain(
    hops: list[tuple[str, str, str, directdl.RemoteFile]],
    installed: str,
    latest: str,
    latest_crc: str,
) -> tuple[str, list[directdl.RemoteFile], list[str]] | None:
    """The patches from ``installed`` to ``latest`` and the CRC each one must produce.

    A hop's entry names the tied archive its version starts from, so its result is checked
    against the CRC the next entry names, and the last against the latest ``.tied.dat``'s.
    ``None`` when no chain of usable hops joins the two.
    """
    by_version: dict[str, tuple[str, str, directdl.RemoteFile]] = {}
    for version, tied_crc, following, diff in hops:
        by_version.setdefault(version, (tied_crc, following, diff))
    current = by_version.get(installed)
    if current is None:
        return None
    base_crc = current[0]
    parts: list[directdl.RemoteFile] = []
    outputs: list[str] = []
    for _ in range(_MAX_HOPS):
        _tied_crc, following, diff = current
        parts.append(diff)
        if following == latest:
            outputs.append(latest_crc)
            return base_crc, parts, outputs
        following_entry = by_version.get(following)
        if following_entry is None:
            return None  # the list does not reach the latest version
        outputs.append(following_entry[0])
        current = following_entry
    return None  # a loop, or a longer chain than Nadare follows


def _archive(
    name: str,
    url: str,
    tied_crc: str,
    installed_size: int,
    *,
    keep: str,
) -> directdl.Archive:
    """The publisher's ``<version>.tied.dat``: an outer zip wrapping the ``.tied`` itself."""
    return directdl.Archive(
        name=name,
        source=directdl.RemoteFile(path=name, url=url),
        unwrap=("zip", "zip"),
        inner_crc32=tied_crc,
        slot="client",  # the file is named after the version (#967)
        installed_size=installed_size,
        keep_as=keep,
    )


def resolve(
    fetch: Fetch | None = None, *, installed_version: str | None = None
) -> directdl.Plan:
    get = fetch if fetch is not None else default_fetch
    meta = _json(get(_GAME_URL + "/game.json", None))

    base = require_https(meta.get("download_url"))
    version = meta.get("last_version")
    exe = meta.get("exe_file")
    last = meta.get("last_file")
    if not isinstance(version, str) or not version:
        raise directdl.DirectError("bd2: missing last_version")
    if not isinstance(exe, str) or not exe:
        raise directdl.DirectError("bd2: missing exe_file")
    if not isinstance(last, dict):
        raise directdl.DirectError("bd2: missing last_file")

    name = last.get("file")
    crc = last.get("tied_crc")
    if not isinstance(name, str) or not name:
        raise directdl.DirectError("bd2: missing last_file.file")
    if not isinstance(crc, str) or not crc:
        raise directdl.DirectError("bd2: missing last_file.tied_crc")

    relative = directdl.safe_relative_path(name.lstrip("/"))
    url = require_https(base.rstrip("/") + "/" + quote(relative, safe="/"))
    installed_size = _unpacked_size(last.get("unziped_size"))
    # Keeping the archive is only worth its disk where a decoder can patch it; without one the
    # install is exactly what it was before #2116.
    keep = kept_archive(version) if xdelta.find() else ""
    full = directdl.Plan(
        game_tag=_GAME_TAG,
        version=version,
        archives=(_archive(relative, url, crc, installed_size, keep=keep),),
        exe=directdl.safe_relative_path(exe),
    )

    wanted = _version(installed_version)
    if wanted is None or wanted == version or not keep:
        return full
    chain = _chain(_hops(meta, base), wanted, version, crc)
    if chain is None:
        return full
    base_crc, parts, outputs = chain
    delta = directdl.Archive(
        name=relative,
        source=directdl.RemoteFile(
            path=relative, url=url, size=_size(last.get("file_size")) or None
        ),
        parts=tuple(parts),
        unwrap=("xdelta", "zip"),
        slot="client",
        installed_size=installed_size,
        chain=directdl.PatchChain(
            base=kept_archive(wanted), base_crc32=base_crc, outputs=tuple(outputs)
        ),
        keep_as=keep,
    )
    return dataclasses.replace(full, archives=(delta,), fallback=full)
