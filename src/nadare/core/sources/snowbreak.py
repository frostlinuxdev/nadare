# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Snowbreak: Containment Zone (Seasun, global PC client).

Seasun publishes one public manifest per release line: every game file with its MD5 and
size, and each file is stored under ``<pathOffset>/<md5>`` next to the manifest. No sign-in
and no launcher are involved (the community launchers install the same way). The game signs
in inside the client, through the Seasun SDK it ships.

The manifest lives in a *branch* folder that changes with each major release line (``DLC7``,
then ``6e54…`` for 2.x, then ``c34e…`` for 3.x). The publisher's download index lists every
branch folder, and each branch publishes its own ``cdn.json`` with the hosts that serve it.
Nadare reads both, so a branch rollover does not need a
release (#2119); the list below is only the fallback for when the index cannot be used, and a
branch Seasun has removed answers 403/404 and the next is tried.

A pak can also name ``base`` (the md5 of the pak an update was made from) and ``diff`` /
``diffSizeBytes`` (a ``HDIFF13`` object at ``<pathOffset>/<diff>``). Those rows go to
:mod:`nadare.core.lastdiff`, which patches the installed pak and leaves everything else to the
whole-file sync (#1963). A pak without a diff, or with a diff field Nadare cannot read, is
installed whole as before.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from .. import directdl, lastdiff
from . import Fetch, default_fetch

CDN = "https://snowbreak-dl.amazingseasuncdn.com/"
#: Newest first. Only used when the publisher's index cannot be read (#2119).
BRANCHES: tuple[str, ...] = ("c34e2650e07e397c7e55e46b3266572c",)
_BRANCH = re.compile(r"^[0-9a-f]{32}$")

#: The public index: one ``<branch>/`` folder per release line, newest has the highest version.
_INDEX_URL = CDN + "?list-type=2&delimiter=/&max-keys=1000"
#: Each branch publishes the hosts that serve it next to its manifest (#2119).
_CDN_JSON = "cdn.json"
#: A manifest starts with its ``version``; the branch probe reads only that much.
_HEAD_BYTES = 512
_VERSION = re.compile(rb'"version"\s*:\s*"([^"]{1,64})"')
#: ``<branch>/`` as the index lists it.
_BRANCH_FOLDER = re.compile(r"^[0-9a-f]{32}/$")
#: Branch versions read this session, for the real network fetch only. A release line's
#: folder never moves to a lower version and a new line gets a new folder, so a second
#: update check needs the index but no branch probe (#2119).
_BRANCH_VERSIONS: dict[str, tuple[int, ...]] = {}


def base_of(branch: str) -> str:
    """The folder that holds ``manifest.json`` and the file objects for ``branch``."""
    if not _BRANCH.match(branch):
        raise directdl.DirectError(f"snowbreak: bad branch {branch!r}")
    return f"{CDN}{branch}/PC/updates/"


EXE = "Game/Binaries/Win64/Game.exe"

#: Parallel downloads. Seasun's CDN caps each connection near 1.6 MB/s and adds them up
#: (2026-11-18: 8 connections 12.8 MB/s, 32 connections 48 MB/s), so the file-count default
#: (16 for Snowbreak's ~1,700 files) left half of a fast line unused (#1611).
WORKERS = 32
_MD5 = re.compile(r"^[0-9a-fA-F]{32}$")


def _size(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise directdl.DirectError(f"snowbreak: bad size for {name!r}")
    return value


def _patch_row(
    pak: dict, remote: directdl.RemoteFile, base: str, offset: str
) -> lastdiff.Row | None:
    """The diff a manifest entry names, or ``None`` when it has none Nadare can use.

    ``base`` is the md5 of the pak the diff was made from, so the row has no old size. A field
    Nadare cannot read only means this pak downloads whole, never a failed plan.
    """
    old_md5 = pak.get("base")
    diff_md5 = pak.get("diff")
    diff_size = pak.get("diffSizeBytes")
    if not old_md5 or not diff_md5:
        return None  # no diff for this pak
    if (
        not isinstance(old_md5, str)
        or not isinstance(diff_md5, str)
        or not _MD5.match(old_md5)
        or not _MD5.match(diff_md5)
    ):
        return None
    if isinstance(diff_size, bool) or not isinstance(diff_size, int) or diff_size <= 0:
        return None
    digest = diff_md5.lower()
    return lastdiff.Row(
        path=remote.path,
        new_md5=remote.md5 or "",
        new_size=remote.size or 0,
        old_md5=old_md5.lower(),
        old_size=None,
        patch=directdl.RemoteFile(
            path=f"{offset}/{digest}",
            url=f"{base}{offset}/{digest}",
            size=diff_size,
            md5=digest,
        ),
    )


def resolve(fetch: Fetch | None = None) -> directdl.Plan:
    """Return every file of the current Snowbreak build.

    The branch and its CDNs come from the publisher's public index; ``BRANCHES`` stays the
    fallback when the index cannot be read or names nothing usable (#2119).
    """
    get = fetch or default_fetch
    known = _BRANCH_VERSIONS if fetch is None else None
    errors: list[str] = []
    branches: list[str] = []
    try:
        branches.append(_newest_branch(get, known))
    except directdl.DirectError as exc:
        errors.append(str(exc))
    for branch in BRANCHES:
        if branch not in branches:
            branches.append(branch)
    for branch in branches:
        base = base_of(branch)
        for one in _cdns(get, branch) or (base,):
            try:
                raw = get(one + "manifest.json", None)
                return _plan(raw, one)
            except directdl.DirectError as exc:
                errors.append(str(exc))
    raise directdl.DirectError(
        "snowbreak: no known download branch answers (Seasun may have started a new one): "
        + "; ".join(errors)
    )


def _newest_branch(get: Fetch, known: dict[str, tuple[int, ...]] | None = None) -> str:
    """The branch folder with the highest manifest version, from the public index.

    ``known`` remembers versions already read, so only new folders are probed.
    """
    raw = get(_INDEX_URL, None)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise directdl.DirectError("snowbreak: the download index is not XML") from exc
    names = root.findall(".//{*}CommonPrefixes/{*}Prefix")  # any S3 listing namespace
    if not names:  # some deployments answer without the namespace
        names = root.findall(".//CommonPrefixes/Prefix")
    best: tuple[tuple[int, ...], str] | None = None
    for element in names:
        folder = element.text or ""
        if not _BRANCH_FOLDER.match(folder):
            continue
        branch = folder[:-1]
        version = known.get(branch) if known is not None else None
        if version is None:
            version = _branch_version(get, branch)
            if version is None:
                continue
            if known is not None:
                known[branch] = version
        if best is None or version > best[0]:
            best = (version, branch)
    if best is None:
        raise directdl.DirectError("snowbreak: the download index names no readable branch")
    return best[1]


def _branch_version(get: Fetch, branch: str) -> tuple[int, ...] | None:
    """The version a branch's manifest starts with, or ``None`` when it does not answer."""
    try:
        raw = get(base_of(branch) + "manifest.json", {"Range": f"bytes=0-{_HEAD_BYTES - 1}"})
    except directdl.DirectError:
        return None
    match = _VERSION.search(raw)
    return _version_key(match.group(1).decode("ascii", "replace")) if match else None


def _version_key(text: str) -> tuple[int, ...] | None:
    """``3.6.0.186`` as numbers, so 3.10 sorts above 3.9; ``None`` for anything else."""
    parts = text.split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _cdns(get: Fetch, branch: str) -> tuple[str, ...]:
    """The manifest folders ``cdn.json`` lists for ``branch``, in the publisher's order."""
    try:
        raw = get(base_of(branch) + _CDN_JSON, None)
    except directdl.DirectError:
        return ()
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    urls = document.get("urls") if isinstance(document, dict) else None
    if not isinstance(urls, list):
        return ()
    found: list[str] = []
    for url in urls:
        base = _cdn_base(url, branch)
        if base is not None and base not in found:
            found.append(base)
    return tuple(found)


def _cdn_base(url: Any, branch: str) -> str | None:
    """``url`` as a manifest folder for ``branch``, or ``None`` for anything else.

    Only the branch's own ``https`` folder is accepted, so a changed or hostile reply can
    never move the whole install to another host, branch or transport (#2119).
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc or "@" in parts.netloc:
        return None
    if parts.query or parts.fragment:
        return None
    if parts.path.rstrip("/") != f"/{branch}/PC/updates":
        return None
    return f"https://{parts.netloc}{parts.path.rstrip('/')}/"


def _plan(raw: bytes, base: str) -> directdl.Plan:
    try:
        manifest = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise directdl.DirectError("snowbreak: manifest is not JSON") from exc
    if not isinstance(manifest, dict):
        raise directdl.DirectError("snowbreak: manifest is not an object")
    version = manifest.get("version")
    paks = manifest.get("paks")
    if not isinstance(version, str) or not version:
        raise directdl.DirectError("snowbreak: manifest has no version")
    if not isinstance(paks, list) or not paks:
        raise directdl.DirectError("snowbreak: manifest lists no files")
    offset = directdl.safe_relative_path(manifest.get("pathOffset"))

    files: list[directdl.RemoteFile] = []
    patches: list[lastdiff.Row] = []
    seen: set[str] = set()
    for pak in paks:
        if not isinstance(pak, dict):
            raise directdl.DirectError("snowbreak: a manifest entry is not an object")
        path = directdl.safe_relative_path(pak.get("name"))
        md5 = pak.get("hash")
        if not isinstance(md5, str) or not _MD5.match(md5):
            raise directdl.DirectError(f"snowbreak: bad MD5 for {path!r}")
        size = _size(pak.get("sizeInBytes"), path)
        key = path.lower()  # Windows paths: one file whatever the case
        if key in seen:
            raise directdl.DirectError(f"snowbreak: {path!r} is listed twice")
        seen.add(key)
        remote = directdl.RemoteFile(
            path=path, url=base + offset + "/" + md5.lower(), size=size, md5=md5.lower()
        )
        files.append(remote)
        row = _patch_row(pak, remote, base, offset)
        if row is not None:
            patches.append(row)
    if EXE.lower() not in seen:
        raise directdl.DirectError(f"snowbreak: the manifest has no {EXE}")
    extra: dict[str, Any] = {"workers": WORKERS}
    if patches:
        extra[lastdiff.EXTRA_KEY] = tuple(patches)
    return directdl.Plan(
        game_tag="snowbreak",
        version=version,
        files=tuple(files),
        exe=EXE,
        prune_files=True,  # #1825: the manifest is the whole install
        extra=extra,
    )
