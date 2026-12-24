# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Duet Night Abyss (Pan Studio / Hero Games, global PC client).

The publisher's launcher downloads the game anonymously ("Direct Mode"): it reads
``VersionManifest.json`` for the current build and ``min_supported_version``, then
``HPatchDiffMd5.json`` for either an incremental directory diff
(``v<installed>_to_v<latest>.hdiff``) or the full diff (``full_<build>.hdiff``, made from an
empty folder), and unpacks or patches it. Nadare does the same with :mod:`nadare.core.hdiffsf`,
so the launcher (whose own update shipped malware on 2026-03-18) never runs.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .. import directdl, hdiffsf
from . import Fetch, default_fetch

#: Newest first; the launcher benchmarks these and picks one. Each serves the same tree.
CDNS: tuple[str, ...] = (
    "https://pan01-cdn-ali-jp.dna-panstudio.com/",
    "https://pan01-cdn-aws-jp.dna-panstudio.com/",
    "https://pan01-cdn-eo-jp.dna-panstudio.com/",
    "https://pan01-cdn-hs-jp.dna-panstudio.com/",
)
PACKAGES = "Packages/Global/WindowsNoEditor/PC_OBT_Global_Pub/"
#: The client's own start stub; it starts ``EM/Binaries/Win64/EM-Win64-Shipping.exe``.
EXE = "EM.exe"
GAME_EXE = "EM/Binaries/Win64/EM-Win64-Shipping.exe"
_BUILD = re.compile(r"^[0-9]{1,9}$")
_VERSION_BUILD = re.compile(r"\(([0-9]{1,9})\)\s*$")
_NUMBER = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,4}){1,3}$")
#: Read this much of a patch for its file list (the 1.8 one takes under 5 KiB).
_HEAD_BYTES = 256 * 1024
_MD5 = re.compile(r"^[0-9a-fA-F]{32}$")


def build_from_version(version: str | None) -> str | None:
    """Extract the numeric build from a version record like ``1.7 (17002)``."""
    if not isinstance(version, str):
        return None
    text = version.strip()
    if _BUILD.match(text):
        return text
    match = _VERSION_BUILD.search(text)
    return match.group(1) if match else None


def _json(raw: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise directdl.DirectError(f"dna: {what} is not JSON") from exc
    if not isinstance(value, dict):
        raise directdl.DirectError(f"dna: {what} is not an object")
    return value


def _size(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise directdl.DirectError(f"dna: bad {what}")
    return value


def _read_diff(
    get: Fetch, folder: str, expected_name: str
) -> tuple[directdl.RemoteFile, int]:
    doc = _json(get(folder + "HPatchDiffMd5.json", None), "diff list")
    entry = doc.get("hdiff_file")
    if not isinstance(entry, dict):
        raise directdl.DirectError("dna: the diff list has no hdiff_file")
    name = entry.get("name")
    if name != expected_name:
        raise directdl.DirectError(f"dna: unexpected diff name {name!r}")
    md5 = entry.get("md5")
    if not isinstance(md5, str) or not _MD5.match(md5):
        raise directdl.DirectError("dna: bad diff md5")
    size = _size(entry.get("size"), "diff size")
    installed = _size(doc.get("new_size", 0), "installed size")
    source = directdl.RemoteFile(path=name, url=folder + name, size=size, md5=md5.lower())
    return source, installed


def _read_delta(get: Fetch, url: str) -> directdl.DirDelta | None:
    """What the patch writes, from the file list at its start (#2888).

    Only the free-space figure depends on it, so a list that cannot be read is no error: the
    update then asks for room for the whole client, as it did before.
    """
    try:
        head = get(url, {"Range": f"bytes=0-{_HEAD_BYTES - 1}"})
        return hdiffsf.dir_delta(head)
    except (directdl.DirectError, hdiffsf.HDiffError):
        return None


def _plan(get: Fetch, cdn: str, installed_build: str | None = None) -> directdl.Plan:
    manifest = _json(get(cdn + PACKAGES + "VersionManifest.json", None), "version manifest")
    build = manifest.get("latest_version")
    number = manifest.get("latest_version_number")
    min_supported = manifest.get("min_supported_version")
    if not isinstance(build, str) or not _BUILD.match(build):
        raise directdl.DirectError(f"dna: bad latest_version {build!r}")
    if not isinstance(number, str) or not _NUMBER.match(number):
        raise directdl.DirectError(f"dna: bad latest_version_number {number!r}")
    if not isinstance(min_supported, str) or not _BUILD.match(min_supported):
        raise directdl.DirectError(f"dna: bad min_supported_version {min_supported!r}")

    if (
        isinstance(installed_build, str)
        and _BUILD.match(installed_build)
        and int(min_supported) <= int(installed_build) < int(build)
    ):
        inc_folder = f"{cdn}{PACKAGES}{number}/{build}/v{installed_build}_to_v{build}/"
        inc_name = f"v{installed_build}_to_v{build}.hdiff"
        try:
            source, installed = _read_diff(get, inc_folder, inc_name)
        except directdl.DirectError as exc:
            if "HTTP 404" not in str(exc):
                raise
        else:
            archive = directdl.Archive(
                name=inc_name,
                source=source,
                unwrap=("hdiff-delta",),
                slot="client",
                installed_size=installed,
                delta=_read_delta(get, source.url),
            )
            return directdl.Plan(
                game_tag="dna",
                version=f"{number} ({build})",
                archives=(archive,),
                exe=EXE,
                extra={
                    "installed_size": installed,
                    "incremental": True,
                    "from_build": installed_build,
                },
            )

    folder = f"{cdn}{PACKAGES}{number}/{build}/full_{build}/"
    name = f"full_{build}.hdiff"
    source, installed = _read_diff(get, folder, name)
    archive = directdl.Archive(
        name=name, source=source, unwrap=("hdiff",), slot="client", installed_size=installed
    )
    return directdl.Plan(
        game_tag="dna",
        version=f"{number} ({build})",
        archives=(archive,),
        exe=EXE,
        extra={"installed_size": installed},
    )


def resolve(
    fetch: Fetch | None = None, *, installed_build: str | None = None
) -> directdl.Plan:
    """The incremental patch when ``installed_build`` qualifies, else the full client."""
    get = fetch or default_fetch
    errors: list[str] = []
    for cdn in CDNS:
        try:
            return _plan(get, cdn, installed_build=installed_build)
        except directdl.DirectError as exc:
            if not directdl.transfer_failed(exc):
                raise  # a bad document is not a network problem: do not paper over it
            errors.append(str(exc))
    raise directdl.DirectError("dna: no CDN answered: " + "; ".join(errors))
