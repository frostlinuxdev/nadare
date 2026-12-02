# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for mongil."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlsplit

from .. import directdl
from ..directdl import require_https
from . import Fetch, default_fetch

_URL = "https://apis.netmarble.com/cpplauncher/api/game/monster2/builds?buildCode=A"
_HEADERS = {
    "X-NM-LAUNCHER-CH": "ypWjRL2aNi",
    "X-NM-LAUNCHER-LANG": "en",
}
_GAME_TAG = "mongil"
_EXE = "STARDIVE.exe"


def _load(fetch: Fetch) -> dict:
    try:
        payload = json.loads(fetch(_URL, dict(_HEADERS)))
    except (ValueError, UnicodeDecodeError) as exc:
        raise directdl.DirectError("mongil: invalid JSON response") from exc
    if not isinstance(payload, dict):
        raise directdl.DirectError("mongil: unexpected response body")
    if payload.get("code") not in (0, "0"):
        raise directdl.DirectError(f"mongil: API error: {payload.get('msg', payload.get('code'))}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise directdl.DirectError("mongil: missing data")
    return data


def _build_seq(data: dict) -> int | None:
    value = data.get("buildSeq")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _installed_size(data: dict) -> int:
    """``buildFullSizeByte``: what the install weighs on disk, not the zip (#1970)."""
    value = data.get("buildFullSizeByte")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 0
    return value


def _partial_entry(data: dict, installed_seq: int) -> dict | None:
    entries = data.get("partialFileList")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        target = entry.get("targetBuildSeq")
        if isinstance(target, bool) or not isinstance(target, int):
            continue
        if target == installed_seq:
            return entry
    return None


def _delta_archive(entry: dict, installed_size: int) -> directdl.Archive | None:
    """The changed-files zip for one starting build, or ``None`` when it is unusable."""
    try:
        url = require_https(entry.get("downloadUrl"))
    except directdl.DirectError:
        return None
    md5 = entry.get("fileHash")
    if not isinstance(md5, str) or not md5:
        return None
    size = entry.get("fileSizeByte")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return None
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not name:
        return None
    try:
        name = quote(directdl.safe_relative_path(name), safe="/")
    except directdl.DirectError:
        return None
    source = directdl.RemoteFile(
        path=name,
        url=url,
        size=size,
        md5=md5,
        headers=tuple(_HEADERS.items()),
    )
    # A delta adds to the installed client instead of replacing it (#1970); its own name
    # keeps its receipt, so the next full zip supersedes both (slot "client", #1822).
    return directdl.Archive(
        name=name,
        source=source,
        unwrap=("zip",),
        stream=True,
        slot="client",
        additive=True,
        installed_size=installed_size,
    )


def _delete_paths(entry: dict, data: dict) -> tuple[str, ...]:
    """The paths the new build dropped: the entry's list, else the response's (#1970)."""
    raw = entry.get("deleteFilePaths")
    if not isinstance(raw, list):
        raw = data.get("deleteFilePaths")
    if not isinstance(raw, list):
        return ()
    paths: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        try:
            path = directdl.safe_relative_path(item)
        except directdl.DirectError:
            continue
        if path not in paths:
            paths.append(path)
    return tuple(paths)


def _full_plan(data: dict, version: str, exe: str) -> directdl.Plan:
    url = require_https(data.get("buildDownloadUrl"))
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not name:
        raise directdl.DirectError("mongil: download URL has no file name")
    name = quote(directdl.safe_relative_path(name), safe="/")

    try:
        size = int(data["buildFileSizeByte"])
    except (KeyError, TypeError, ValueError) as exc:
        raise directdl.DirectError("mongil: invalid buildFileSizeByte") from exc

    md5 = data.get("buildFileHash")
    if not isinstance(md5, str) or not md5:
        raise directdl.DirectError("mongil: missing buildFileHash")

    source = directdl.RemoteFile(
        path=name,
        url=url,
        size=size,
        md5=md5,
        headers=tuple(_HEADERS.items()),
    )
    # The zip is named per build: the slot lets the next build prune this one (#967, #1822).
    archive = directdl.Archive(
        name=name,
        source=source,
        unwrap=("zip",),
        stream=True,
        slot="client",
        installed_size=_installed_size(data),
    )
    extra: dict[str, Any] = {}
    build_seq = _build_seq(data)
    if build_seq is not None:
        extra["build_seq"] = build_seq
    return directdl.Plan(
        game_tag=_GAME_TAG,
        version=version,
        archives=(archive,),
        exe=directdl.safe_relative_path(exe),
        extra=extra,
    )


def resolve(
    fetch: Fetch | None = None, *, installed_seq: int | None = None
) -> directdl.Plan:
    fetch = fetch or default_fetch
    data = _load(fetch)

    version = data.get("buildVersion")
    if not isinstance(version, str) or not version:
        raise directdl.DirectError("mongil: missing buildVersion")
    exe = data.get("executeFileName") or _EXE
    if not isinstance(exe, str):
        raise directdl.DirectError("mongil: invalid executeFileName")

    full = _full_plan(data, version, exe)
    if isinstance(installed_seq, bool) or not isinstance(installed_seq, int):
        return full
    if _build_seq(data) is None:
        return full  # without the new sequence it could not be recorded for the next update
    entry = _partial_entry(data, installed_seq)
    if entry is None:
        return full
    delta = _delta_archive(entry, _installed_size(data))
    if delta is None:
        return full

    extra = dict(full.extra)
    return directdl.Plan(
        game_tag=_GAME_TAG,
        version=version,
        archives=(delta,),
        exe=directdl.safe_relative_path(exe),
        extra=extra,
        remove_paths=_delete_paths(entry, data),
        fallback=full,
    )
