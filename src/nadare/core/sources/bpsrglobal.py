# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Blue Protocol: Star Resonance (global, A Plus).

The publisher serves three plain text files under ``https://pc-download.playbpsr.com/apj_obt/``:

* ``branch.txt`` names the active release tree (``<tree>=release``);
* ``<tree>/last/verlist.txt`` gives the current version, the MD5 of ``md5list.txt``, and the
  version chain used to identify adjacent updates;
* ``<tree>/last/md5list.txt`` lists every installed file as ``md5,size,path`` (changed files
  append ``patch_md5,patch_size`` for per-file ``HDIFF13&zlib`` diffs at
  ``<tree>/<version>/patches/<path>.hdiff``, applied via :mod:`nadare.core.lastdiff`, #2115).

Fresh installs download ``<tree>/<version>/game_mini.zip`` (unwrapped without its leading
``game_mini/`` folder); updates, verifies and repairs use the complete per-file manifest at
``<tree>/<version>/game_mini/<path>``. Every request and redirect stays on
``pc-download.playbpsr.com`` over HTTPS.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote, urlsplit

from .. import directdl, lastdiff
from . import Fetch, default_fetch

HOST = "pc-download.playbpsr.com"
BASE_URL = f"https://{HOST}/apj_obt"
BRANCH_URL = f"{BASE_URL}/branch.txt"
EXE = "BPSR.exe"
ZIP_PREFIX = "game_mini/"
#: Key in ``Plan.extra``: 5-column ``md5list.txt`` patch entries before binding to local md5s.
PATCHES_EXTRA_KEY = "hdiff_patches"

_TREE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
_MD5 = re.compile(r"^[0-9a-fA-F]{32}$")


def url_allowed(url: str) -> bool:
    """True only for HTTPS URLs on ``pc-download.playbpsr.com`` (default port, no userinfo)."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return False
    if port not in (None, 443):
        return False
    return (parts.hostname or "").lower() == HOST


def _default_fetch(url: str, headers: Mapping[str, str] | None = None) -> bytes:
    """Fetch a feed document with retries, keeping redirects on ``pc-download.playbpsr.com``."""
    return default_fetch(url, headers, redirect_allowed=url_allowed)


def _decode(raw: bytes, what: str) -> str:
    if not isinstance(raw, bytes):
        raise directdl.DirectError(f"bpsr: {what} is not bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise directdl.DirectError(f"bpsr: {what} is not valid UTF-8") from exc


def parse_branch(raw: bytes) -> str:
    """Return the active ``=release`` tree name from ``branch.txt``."""
    text = _decode(raw, "branch.txt")
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        tree, sep, channel = stripped.partition("=")
        if not sep:
            raise directdl.DirectError(f"bpsr: malformed branch.txt line {stripped!r}")
        if channel.strip() != "release":
            continue
        name = tree.strip()
        if not _TREE.fullmatch(name) or "/" in name or "\\" in name or name in (".", ".."):
            raise directdl.DirectError(f"bpsr: unsafe tree name {name!r}")
        directdl.safe_relative_path(name)
        found.append(name)
    unique = list(dict.fromkeys(found))
    if len(unique) != 1:
        raise directdl.DirectError("bpsr: branch.txt does not name a single release tree")
    return unique[0]


def parse_verlist(raw: bytes) -> tuple[str, str]:
    """Return ``(version, md5list_md5)`` from ``verlist.txt``."""
    text = _decode(raw, "verlist.txt")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise directdl.DirectError("bpsr: verlist.txt is empty")
    parts = lines[0].split(",")
    if len(parts) < 2:
        raise directdl.DirectError("bpsr: verlist.txt has too few columns")
    version = parts[0].strip()
    md5_hex = parts[1].strip()
    if not _VERSION.fullmatch(version):
        raise directdl.DirectError(f"bpsr: bad version {version!r}")
    if not _MD5.fullmatch(md5_hex):
        raise directdl.DirectError(f"bpsr: bad md5list hash {md5_hex!r}")
    return version, md5_hex.lower()


@dataclass(frozen=True)
class PatchEntry:
    """One 5-column ``md5list.txt`` patch entry before binding to the previous version's md5."""

    path: str
    new_md5: str
    new_size: int
    patch: directdl.RemoteFile


def _versions(raw: bytes, version: str) -> tuple[str, ...]:
    text = _decode(raw, "verlist.txt")
    first = next((line for line in text.splitlines() if line.strip()), "")
    parts = first.split(",")
    if len(parts) < 3:
        return ()
    chain = tuple(token.strip() for token in parts[2].split("|"))
    if chain[-1] != version or len(set(chain)) != len(chain):
        return ()
    return chain if all(_VERSION.fullmatch(v) for v in chain) else ()


def parse_verlist_prev(raw: bytes, version: str) -> str | None:
    """Return the version immediately before the requested release."""
    versions = _versions(raw, version)
    return versions[-2] if len(versions) > 1 else None


def _parse_md5list(
    raw: bytes, *, file_base: str, patch_base: str | None = None
) -> tuple[tuple[directdl.RemoteFile, ...], int, tuple[PatchEntry, ...]]:
    """Parse ``md5list.txt`` into file entries and (when ``patch_base`` is set) patch entries."""
    text = _decode(raw, "md5list.txt")
    base = file_base.rstrip("/")
    pbase = patch_base.rstrip("/") if patch_base is not None else None
    files: list[directdl.RemoteFile] = []
    patches: list[PatchEntry] = []
    seen: set[str] = set()
    total_bytes = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split(",")
        if len(parts) not in (3, 5):
            raise directdl.DirectError(f"bpsr: malformed md5list row: {line!r}")
        md5_raw, size_raw, path_raw = parts[0], parts[1], parts[2]
        if not _MD5.fullmatch(md5_raw):
            raise directdl.DirectError(f"bpsr: bad MD5 {md5_raw!r}")
        if not (size_raw.isascii() and size_raw.isdigit()):
            raise directdl.DirectError(f"bpsr: bad size {size_raw!r}")
        size = int(size_raw)
        path = directdl.safe_relative_path(path_raw)
        if path.lower().endswith(".hdiff"):
            continue
        key = path.lower()
        if key in seen:
            raise directdl.DirectError(f"bpsr: {path!r} is listed twice")
        seen.add(key)
        quoted = quote(path, safe="/")
        url = f"{base}/{quoted}"
        if not url_allowed(url):
            raise directdl.DirectError(f"bpsr: disallowed file URL {url!r}")
        md5_lower = md5_raw.lower()
        files.append(directdl.RemoteFile(path=path, url=url, size=size, md5=md5_lower))
        total_bytes += size
        if len(parts) == 5 and pbase is not None:
            patch_md5_raw, patch_size_raw = parts[3].strip(), parts[4].strip()
            if (
                _MD5.fullmatch(patch_md5_raw)
                and patch_size_raw.isascii()
                and patch_size_raw.isdigit()
            ):
                patch_size = int(patch_size_raw)
                patch_url = f"{pbase}/{quoted}.hdiff"
                if patch_size > 0 and url_allowed(patch_url):
                    patches.append(
                        PatchEntry(
                            path=path,
                            new_md5=md5_lower,
                            new_size=size,
                            patch=directdl.RemoteFile(
                                path=f"patches/{path}.hdiff",
                                url=patch_url,
                                size=patch_size,
                                md5=patch_md5_raw.lower(),
                            ),
                        )
                    )
    if not files:
        raise directdl.DirectError("bpsr: md5list.txt lists no files")
    if EXE.lower() not in seen:
        raise directdl.DirectError(f"bpsr: md5list.txt has no {EXE}")
    return tuple(files), total_bytes, tuple(patches)


def parse_md5list(raw: bytes, *, file_base: str) -> tuple[tuple[directdl.RemoteFile, ...], int]:
    """Parse ``md5list.txt`` into per-file :class:`~nadare.core.directdl.RemoteFile` items."""
    files, total_bytes, _patches = _parse_md5list(raw, file_base=file_base)
    return files, total_bytes


def patch_rows(
    plan: directdl.Plan,
    prev_md5s: Mapping[str, str],
    *,
    installed: str | None = None,
) -> tuple[lastdiff.Row, ...]:
    """Bind a plan's ``.hdiff`` entries to the installed version's recorded file md5s (#2115).

    Returns an empty tuple when ``installed`` is not the single-hop predecessor named in
    ``verlist.txt``, or when no previous md5s are known; the whole-file sync then runs as usual.
    """
    extra = plan.extra if isinstance(plan.extra, Mapping) else {}
    entries = extra.get(PATCHES_EXTRA_KEY)
    if not entries or not prev_md5s:
        return ()
    prev_version = extra.get("prev_version")
    if installed is not None and (not isinstance(prev_version, str) or installed != prev_version):
        return ()
    by_path = {
        path.lower(): digest.lower()
        for path, digest in prev_md5s.items()
        if isinstance(path, str) and isinstance(digest, str) and _MD5.fullmatch(digest)
    }
    rows: list[lastdiff.Row] = []
    for entry in entries:
        if not isinstance(entry, PatchEntry):
            continue
        old_md5 = by_path.get(entry.path.lower())
        if old_md5 is None:
            continue
        rows.append(
            lastdiff.Row(
                path=entry.path,
                new_md5=entry.new_md5,
                new_size=entry.new_size,
                old_md5=old_md5,
                old_size=None,
                patch=entry.patch,
            )
        )
    return tuple(rows)


def _release(
    get: Fetch, tree: str, *, wanted: str | None = None
) -> directdl.Plan:
    location = f"{wanted}/game_mini" if wanted else "last"
    base = f"{BASE_URL}/{tree}/{location}"
    ver_raw = get(f"{base}/verlist.txt", None)
    version, expected_md5 = parse_verlist(ver_raw)
    if wanted and version != wanted:
        raise directdl.DirectError("bpsr: wrong version in update history")
    versions = _versions(ver_raw, version)
    md5list_raw = get(f"{base}/md5list.txt", None)
    if hashlib.md5(md5list_raw).hexdigest() != expected_md5:
        raise directdl.DirectError("bpsr: md5list.txt hash does not match verlist.txt")
    file_base = f"{BASE_URL}/{tree}/{version}/game_mini"
    patch_base = f"{BASE_URL}/{tree}/{version}/patches"
    files, total_bytes, patches = _parse_md5list(
        md5list_raw, file_base=file_base, patch_base=patch_base
    )
    archive_url = f"{BASE_URL}/{tree}/{version}/game_mini.zip"
    extra: dict[str, Any] = {
        "tree": tree,
        "archive_url": archive_url,
        "total_bytes": total_bytes,
    }
    if len(versions) >= 2:
        extra["prev_version"] = versions[-2]
        extra["versions"] = versions
    if patches:
        extra[PATCHES_EXTRA_KEY] = patches
    return directdl.Plan(
        game_tag="bpsr",
        version=version,
        files=files,
        exe=EXE,
        redirect_allowed=url_allowed,
        extra=extra,
    )


def history(versions: tuple[str, ...], installed: str, target: str) -> tuple[str, ...]:
    """Only the intermediate releases of a published update of at most ten hops."""
    if not versions or versions[-1] != target or installed not in versions:
        return ()
    if len(set(versions)) != len(versions) or not all(_VERSION.fullmatch(v) for v in versions):
        return ()
    later = versions[versions.index(installed) + 1 :]
    return later[:-1] if len(later) <= lastdiff.MAX_STEPS else ()


def patch_chains(
    plan: directdl.Plan,
    installed: str,
    md5s: Mapping[str, str],
    *,
    fetch: Fetch | None = None,
) -> dict[str, tuple[lastdiff.Row, ...]]:
    """Bind adjacent patches by path, carrying unchanged files through each release."""
    middle = history(plan.extra.get("versions", ()), installed, plan.version)
    tree = plan.extra.get("tree")
    if not middle or not md5s or not isinstance(tree, str) or not _TREE.fullmatch(tree):
        return {}
    initial = {path.lower(): digest for path, digest in md5s.items()}
    previous = initial
    chains: dict[str, tuple[lastdiff.Row, ...]] = {}
    for version in (*middle, plan.version):
        release = plan
        if version != plan.version:
            release = _release(fetch or _default_fetch, tree, wanted=version)
        if release.extra.get("prev_version") != installed:
            return {}
        next_chains = {}
        for row in patch_rows(release, previous, installed=installed):
            path = row.path.lower()
            if row.old_md5 == row.new_md5:
                continue
            if row.old_md5 == initial.get(path):
                next_chains[path] = (row,)
            elif path in chains:
                prior = chains[path]
                next_chains[path] = (*prior, replace(row, old_size=prior[-1].new_size))
        current = {f.path.lower(): f.md5 for f in release.files}
        for file in release.files:
            path = file.path.lower()
            steps = chains.get(path)
            if steps and (file.md5, file.size) == (steps[-1].new_md5, steps[-1].new_size):
                next_chains[path] = steps
        previous = current
        chains = next_chains
        installed = version

    # Additions, gaps, reversions and non-saving chains stay with the final sync.
    return {
        file.path: tuple(replace(row, path=file.path) for row in steps)
        for file in plan.files
        if (steps := chains.get(file.path.lower()))
        and file.md5 != initial.get(file.path.lower())
        and sum(row.patch.size for row in steps) < file.size
    }


def resolve(fetch: Fetch | None = None) -> directdl.Plan:
    """Resolve the current global Blue Protocol: Star Resonance per-file manifest plan."""
    get = fetch or _default_fetch
    return _release(get, parse_branch(get(BRANCH_URL, None)))


def fresh_archive_plan(plan: directdl.Plan) -> directdl.Plan:
    """Build the single-zip fresh-install plan for a resolved BPSR manifest ``plan``."""
    archive_url = str(plan.extra.get("archive_url") or "")
    if not url_allowed(archive_url):
        raise directdl.DirectError(f"bpsr: disallowed archive URL {archive_url!r}")
    archive = directdl.Archive(
        name="game_mini.zip",
        source=directdl.RemoteFile(path="game_mini.zip", url=archive_url),
        unwrap=("zip",),
        stream=True,  # ranged reads apply the redirect allow-list too (#1798)
        strip_prefix=ZIP_PREFIX,
    )
    return directdl.Plan(
        game_tag=plan.game_tag,
        version=plan.version,
        archives=(archive,),
        exe=plan.exe,
        redirect_allowed=plan.redirect_allowed,
        extra=dict(plan.extra),
    )
