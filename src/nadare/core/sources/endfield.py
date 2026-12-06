# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for endfield."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from .. import directdl, endfieldpatch
from ..directdl import require_https
from . import Fetch, default_fetch, ungzip

API = (
    "https://launcher.gryphline.com/api/game/get_latest"
    "?appcode=YDUTE5gscDZ229CW&channel=6&sub_channel=6"
)


def _mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise directdl.DirectError(f"{what} is not an object")
    return value


def _size(value: Any, what: str) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        raise directdl.DirectError(f"{what} is not a size") from None
    if size < 0:
        raise directdl.DirectError(f"{what} is negative")
    return size


def _basename(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not name:
        raise directdl.DirectError("pack url has no file name")
    return directdl.safe_relative_path(quote(unquote(name), safe=""))


def _archive_name(first_url: str) -> str:
    name = _basename(first_url)
    stem, dot, suffix = name.rpartition(".")
    if dot and suffix.isdigit():
        name = stem
    return directdl.safe_relative_path(name)


def _load(fetch: Fetch, url: str) -> Mapping[str, Any]:
    data = ungzip(fetch(url, None))
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        raise directdl.DirectError("endfield API returned invalid JSON") from None
    return _mapping(payload, "endfield API response")


def _patch_extra(root: Mapping[str, Any], installed: str, version: str) -> dict[str, Any]:
    """The plan's patch entry for ``installed``, or why there is none (#1936)."""
    if root.get("request_version") != installed:
        return {endfieldpatch.NO_PATCH_KEY: "the version check answered for another version"}
    if root.get("patch") is None:
        return {endfieldpatch.NO_PATCH_KEY: f"no patch from {installed}"}
    try:
        info = endfieldpatch.from_reply(root.get("patch"), installed, version)
    except directdl.DirectError as exc:
        return {endfieldpatch.NO_PATCH_KEY: f"the patch offered is incomplete ({exc})"}
    return {endfieldpatch.EXTRA_KEY: info}


def resolve(
    fetch: Fetch | None = None, *, installed_version: str | None = None
) -> directdl.Plan:
    fetch = fetch or default_fetch
    # An installed version safe to put in the query: anything else asks without it (#1936).
    asked = directdl.plain_version_name(installed_version)
    failed = False
    root: Mapping[str, Any] | None = None
    if asked:
        # The installed version gets the publisher's patch from it, when there is one.
        try:
            root = _load(fetch, API + "&version=" + quote(str(installed_version), safe=""))
            if root.get("action") != 1:
                root = None
        except directdl.DirectError:
            root = None
        failed = root is None
    if root is None:
        root = _load(fetch, API)
    if root.get("action") != 1:
        raise directdl.DirectError(f"endfield API error: {root.get('action')!r}")
    version = root.get("version")
    if not isinstance(version, str) or not version:
        raise directdl.DirectError("endfield API response has no version")

    pkg = _mapping(root.get("pkg"), "pkg")
    raw_packs = pkg.get("packs")
    if not isinstance(raw_packs, list) or not raw_packs:
        raise directdl.DirectError("endfield API response has no packs")

    parts: list[directdl.RemoteFile] = []
    total = 0
    for index, raw in enumerate(raw_packs, start=1):
        pack = _mapping(raw, f"pack {index}")
        url = require_https(pack.get("url"), f"pack {index} url")
        size = _size(pack.get("package_size"), f"pack {index} size")
        md5 = pack.get("md5")
        if not isinstance(md5, str) or not md5:
            raise directdl.DirectError(f"pack {index} has no md5")
        parts.append(
            directdl.RemoteFile(
                path=_basename(url),
                url=url,
                size=size,
                md5=md5,
            )
        )
        total += size

    # Without a usable patch an update streams every part again, and that is the size to
    # show (#1966); with one, the patch's own figures are (#1936).
    extra: dict[str, Any] = {directdl.FULL_UPDATE_KEY: True}
    if failed:
        extra[endfieldpatch.NO_PATCH_KEY] = "the version check for the installed version failed"
    elif asked:
        found = _patch_extra(root, str(installed_version), version)
        if endfieldpatch.EXTRA_KEY in found:
            extra = found
        else:
            extra.update(found)

    name = _archive_name(parts[0].url)
    source = directdl.RemoteFile(
        path=name,
        url=parts[0].url,
        size=total,
    )
    return directdl.Plan(
        game_tag="endfield",
        version=version,
        archives=(
            # Renamed every build (Beyond_Release_v1d7-...): the slot lets the next version
            # prune what this one installed (#967).
            directdl.Archive(
                name=name, source=source, parts=tuple(parts), stream=True, slot="client"
            ),
        ),
        exe="Endfield.exe",
        extra=extra,
    )
