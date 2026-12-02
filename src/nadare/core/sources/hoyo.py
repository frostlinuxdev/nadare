# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for hoyo."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import directdl, paths
from . import Fetch, default_fetch, ungzip

log = logging.getLogger(__name__)

#: Games that ship as Sophon chunk manifests, keyed by their branch API game id.
_SOPHON_GAME_IDS: dict[str, str] = {
    "hk4e_global": "gopR6Cufr3",
    "nap_global": "U5hbdsT9W7",
    "hkrpg_global": "4ziysqXOQ8",
    "bh3_global": "5TIVvvcwtM",
}

#: Manifest fields beyond ``game``, per game. ``"audio"`` means the chosen language;
#: other names are literal fields (Hi3's assets are one ``asb`` manifest, not audio).
_SOPHON_EXTRA_MANIFESTS: dict[str, tuple[str, ...]] = {
    "hk4e_global": ("audio",),
    "nap_global": ("audio",),
    "hkrpg_global": ("audio",),
    "bh3_global": ("asb",),
}

_BRANCHES_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D="
)
_BUILD_URL = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch={branch}&package_id={package_id}&password={password}"
)
_CONFIGS_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameConfigs"
    "?launcher_id=VYTpXlbWo8"
)

#: The in-game deleted-content list is a small file of paths; anything this large is not it.
_MAX_BLACKLIST_BYTES = 4 << 20
#: The game writes the list as one JSON object per line and names the deleted file in
#: ``fileName``. This layout is as observed in the file the game itself keeps, not a
#: published format (#1959).
_BLACKLIST_FIELD = "fileName"
#: Star Rail mirrors these two folders: a name under one is the same asset under the other,
#: and the list may name either (#1959).
_MIRRORED_ASSET_DIRS = (
    "StarRail_Data/StreamingAssets/",
    "StarRail_Data/Persistent/",
)

#: A predownload version tag ("3.4.0"); it becomes part of file and folder names.
_SAFE_TAG = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,31}")

_TITLES: dict[str, tuple[str, str]] = {
    "hk4e_global": ("genshin", "GenshinImpact.exe"),
    "nap_global": ("zzz", "ZenlessZoneZero.exe"),
    "hkrpg_global": ("hsr", "StarRail.exe"),
    "bh3_global": ("hi3", "BH3.exe"),
}


def resolve(
    biz: str, fetch: Fetch | None = None, language: str = "en-us"
) -> directdl.Plan:
    """Return the latest full download plan for ``biz``."""
    # Every title ships as Sophon chunk manifests; the frozen getGamePackages API is not read
    # (#1971).
    if biz not in _SOPHON_GAME_IDS:
        raise directdl.DirectError(f"unknown hoyo biz: {biz}")
    return _sophon_plan(biz, fetch or default_fetch, language)


def resolve_predownload(
    biz: str, fetch: Fetch | None = None, language: str = "en-us"
) -> directdl.Plan | None:
    """The plan for the next version when the publisher offers one, else ``None``."""
    if biz not in _SOPHON_GAME_IDS:
        return None
    fetch = fetch or default_fetch
    branches = _branches(biz, fetch)
    if not branches or not isinstance(branches[0], Mapping):
        return None
    main = branches[0].get("main")
    pre = branches[0].get("pre_download")
    if not isinstance(pre, Mapping):
        return None
    if isinstance(main, Mapping) and pre.get("tag") == main.get("tag"):
        return None
    tag = pre.get("tag")
    if not isinstance(tag, str) or not _SAFE_TAG.fullmatch(tag):
        # The tag names the package and the cache folder on disk: refuse anything path-like.
        raise directdl.DirectError(f"invalid hoyo predownload version: {tag!r}")
    branch_name = pre.get("branch") or "predownload"
    if not isinstance(branch_name, str) or not re.fullmatch(
        r"[a-z][a-z0-9_]{0,31}", branch_name
    ):
        raise directdl.DirectError(f"invalid hoyo predownload branch: {branch_name!r}")
    return _sophon_plan(
        biz,
        fetch,
        language,
        branch_key="pre_download",
        branch_name=branch_name,
        branches=branches,
    )


def _sophon_plan(
    biz: str,
    fetch: Fetch,
    language: str,
    branch_key: str = "main",
    branch_name: str = "main",
    branches: list[Mapping[str, Any]] | None = None,
) -> directdl.Plan:
    """Build a plan from the live Sophon chunk manifests for ``biz``.

    ``branch_key`` names the object in the branch reply (``main`` or ``pre_download``);
    ``branch_name`` is the branch the getBuild endpoint is asked for; ``branches`` is the
    branch list when the caller already read it.
    """
    game_tag, exe = _TITLES[biz]
    if branches is None:
        branches = _branches(biz, fetch)
    if not branches:
        raise directdl.DirectError(f"no hoyo branch for {biz}")
    selected = branches[0].get(branch_key) if isinstance(branches[0], Mapping) else None
    if not isinstance(selected, Mapping):
        if branch_key == "main":
            raise directdl.DirectError(f"hoyo branch for {biz} has no main build")
        raise directdl.DirectError(f"hoyo branch for {biz} has no {branch_key} build")
    version = _text(selected.get("tag"), "version")
    package_id = _text(selected.get("package_id"), "package_id")
    password = _text(selected.get("password"), "password")

    build = _load_from(
        _BUILD_URL.format(
            branch=branch_name, package_id=package_id, password=password
        ),
        fetch,
        "hoyo builds",
    )
    manifests = _items(build.get("manifests"), "manifests")
    extra_fields = _SOPHON_EXTRA_MANIFESTS[biz]
    game_entry: Mapping[str, Any] | None = None
    #: Required field name -> every manifest of it, keyed by ``matching_field``. A language
    #: can be split over several manifests: ZZZ 3.4.0 names its chapter voice packs
    #: ``en-us-10100``, ``en-us-10101``, ... and keeps only the shared files in ``en-us``.
    extra_entries: dict[str, dict[str, Mapping[str, Any]]] = {}
    for entry in manifests:
        field = entry.get("matching_field")
        if field == "game" and game_entry is None:
            game_entry = entry
            continue
        for required in extra_fields:
            if required == "audio":
                if not isinstance(field, str):
                    continue
                if field != language and not field.startswith(f"{language}-"):
                    continue
            elif field != required:
                continue
            extra_entries.setdefault(required, {}).setdefault(field, entry)
            break
    if game_entry is None:
        raise directdl.DirectError(f"no hoyo game manifest for {biz}")
    for required in extra_fields:
        wanted = language if required == "audio" else required
        if wanted not in extra_entries.get(required, {}):
            if required == "audio":
                raise directdl.DirectError(
                    f"no hoyo audio manifest for language {language}"
                )
            raise directdl.DirectError(f"no hoyo {required} manifest for {biz}")

    packages = [
        _sophon_package(
            game_entry, f"{game_tag}-{version}", _supersedes(game_tag, None)
        )
    ]
    for required in extra_fields:
        entries = extra_entries[required]
        wanted = language if required == "audio" else required
        # The split packs go before the base one: when the installed version kept a single
        # receipt for the whole language, each pack's own receipt then protects the files
        # the base manifest no longer lists, rather than the base pack pruning them first.
        for field in sorted(field for field in entries if field != wanted):
            packages.append(
                _sophon_package(
                    entries[field],
                    f"{game_tag}-{version}-audio-{field}",
                    _supersedes(game_tag, field),
                )
            )
        if required == "audio":
            name = f"{game_tag}-{version}-audio-{language}"
            supersedes = _supersedes(game_tag, language)
        else:
            name = f"{game_tag}-{version}-{required}"
            supersedes = _supersedes(game_tag, None, extra=required)
        packages.append(_sophon_package(entries[wanted], name, supersedes))
    return directdl.Plan(
        game_tag=game_tag,
        version=version,
        archives=(),
        exe=exe,
        sophon=tuple(packages),
    )


def _branches(biz: str, fetch: Fetch) -> list[Mapping[str, Any]]:
    branch = _load_from(_BRANCHES_URL + _SOPHON_GAME_IDS[biz], fetch, "hoyo branches")
    return _items(branch.get("game_branches"), "game_branches")


# ------------------------------------------------- the player's deleted in-game content
def blacklist_path(biz: str, fetch: Fetch | None = None) -> str | None:
    """Where ``biz`` records the files the player deleted in the game, or ``None``.

    The launcher's ``getGameConfigs`` names the file (``blacklist_dir``); only a plain
    relative path inside the game folder is accepted, so a changed or hostile reply can
    never point the reader outside the install (#1959).
    """
    game_id = _SOPHON_GAME_IDS.get(biz)
    if game_id is None:
        return None
    configs = _load_from(_CONFIGS_URL, fetch or default_fetch, "hoyo configs")
    for config in _items(configs.get("launch_configs"), "launch_configs"):
        game = config.get("game")
        if not isinstance(game, Mapping) or game.get("id") != game_id:
            continue
        value = config.get("blacklist_dir")
        if not isinstance(value, str) or not value.strip():
            return None
        return _game_relative(value)
    return None


def _game_relative(value: str) -> str | None:
    """``value`` as a plain path inside the game folder, or ``None``.

    A path with a ``..`` segment is refused outright, whatever it would normalise to: the
    launcher never names the deleted-content list that way (#1959).
    """
    if ".." in value.replace("\\", "/").split("/"):
        return None
    try:
        return paths.check_relative(value, paths.MANIFEST_PATHS)
    except paths.PathProblem:
        return None


def read_blacklist(install_dir: Path | str, relative: str) -> frozenset[str] | None:
    """The game paths listed in the game's own deleted-content file, or ``None``.

    The file has one JSON object per line, as the game writes it (not a published format);
    each row names a path in ``fileName``. A line that does not parse, or has no string
    ``fileName``, is skipped without losing the other lines. Every path is kept relative to
    the game folder and inside it, and a symlink, a directory or an oversized file is never
    read (#1959).
    """
    if not install_dir or not relative:
        return None
    try:
        fd = os.open(
            Path(install_dir) / relative,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return None  # a player who deleted nothing has no file: nothing to say
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BLACKLIST_BYTES:
            return None
        raw = os.read(fd, _MAX_BLACKLIST_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > _MAX_BLACKLIST_BYTES:
        log.info("ignoring %s: it is larger than %d bytes", relative, _MAX_BLACKLIST_BYTES)
        return None
    text = raw.decode("utf-8-sig", errors="replace")
    excluded: set[str] = set()
    rows = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        rows += 1
        path = _blacklist_row(line)
        if path is not None:
            excluded.update(_asset_twins(path))
    if rows and not excluded:
        log.info("ignoring %s: it lists no game paths", relative)
    return frozenset(excluded)


def _blacklist_row(line: str) -> str | None:
    """The game path on one line of the game's list, or ``None`` when the line is not a row."""
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, Mapping):
        return None
    value = row.get(_BLACKLIST_FIELD)
    if not isinstance(value, str):
        return None
    return _game_relative(value)


def _asset_twins(path: str) -> tuple[str, ...]:
    """``path`` plus the same asset under the folder Star Rail mirrors it with (#1959)."""
    lowered = path.lower()
    for first, second in (_MIRRORED_ASSET_DIRS, _MIRRORED_ASSET_DIRS[::-1]):
        prefix = first.lower()
        if lowered == prefix.rstrip("/"):
            return path, second.rstrip("/")
        if lowered.startswith(prefix):
            return path, second + path[len(first) :]
    return (path,)


def excluded_paths(
    biz: str, install_dir: Path | str, fetch: Fetch | None = None
) -> frozenset[str]:
    """The game paths ``biz`` must not download again, for Update and Repair (#1959).

    Any problem (the API, an unreadable or unknown file) means no exclusions: the update
    then runs exactly as it did before.
    """
    try:
        relative = blacklist_path(biz, fetch)
    except directdl.DirectError as exc:
        log.debug("%s: no in-game deleted-content list from the launcher (%s)", biz, exc)
        return frozenset()
    if not relative:
        return frozenset()
    return read_blacklist(install_dir, relative) or frozenset()


#: The only compression the Sophon reader decodes (zstd); anything else is a format change.
_ZSTD = 1


def _sophon_package(entry: Mapping[str, Any], name: str, supersedes: str = "") -> Any:
    from ..sophon import SophonPackage

    manifest = entry.get("manifest")
    manifest_download = entry.get("manifest_download")
    chunk_download = entry.get("chunk_download")
    stats = entry.get("stats")
    if not all(
        isinstance(value, Mapping)
        for value in (manifest, manifest_download, chunk_download, stats)
    ):
        raise directdl.DirectError(f"hoyo manifest {name} is incomplete")
    if manifest_download.get("encryption") != 0 or chunk_download.get("encryption") != 0:
        raise directdl.DirectError(f"hoyo manifest {name} is encrypted")
    for block in (manifest_download, chunk_download):
        compression = block.get("compression")
        if isinstance(compression, bool) or compression != _ZSTD:
            raise directdl.DirectError(
                f"hoyo manifest {name} is compressed in an unknown way ({compression!r})"
            )
    manifest_id = _text(manifest.get("id"), "manifest id")
    prefix = _url(manifest_download.get("url_prefix")).rstrip("/")
    suffix = manifest_download.get("url_suffix") or ""
    if not isinstance(suffix, str):
        raise directdl.DirectError(f"invalid hoyo manifest suffix for {name}")
    chunk_suffix = chunk_download.get("url_suffix") or ""
    if not isinstance(chunk_suffix, str):
        raise directdl.DirectError(f"invalid hoyo chunk suffix for {name}")
    raw_checksum = manifest.get("checksum")
    if raw_checksum is None:
        manifest_md5 = ""
    elif isinstance(raw_checksum, str):
        manifest_md5 = raw_checksum.strip()
    else:
        raise directdl.DirectError(f"invalid hoyo manifest checksum for {name}")
    manifest_size = _optional_size(manifest.get("compressed_size"))
    return SophonPackage(
        name=directdl.safe_relative_path(name),
        manifest_url=f"{prefix}/{manifest_id}{suffix}",
        chunk_url=_url(chunk_download.get("url_prefix")).rstrip("/"),
        manifest_id=manifest_id,
        size=_size(stats.get("uncompressed_size")),
        supersedes=supersedes,
        compressed_size=_stat_size(stats.get("compressed_size")),
        manifest_md5=manifest_md5,
        manifest_size=manifest_size,
        chunk_suffix=chunk_suffix,
    )


def _supersedes(
    game_tag: str, language: str | None, extra: str | None = None
) -> str:
    """The names of earlier versions of a package: ``zzz-<version>`` or one of its extras.

    An extra (``audio-<language>`` or Hi3's ``asb``) has a dash, so the game pattern never
    matches one and one extra never matches another.
    """
    tag = re.escape(game_tag)
    if extra is not None:
        return rf"{tag}-[^-/]+-{re.escape(extra)}"
    if language is None:
        return rf"{tag}-[^-/]+"
    return rf"{tag}-[^-/]+-audio-{re.escape(language)}"


def _load_from(url: str, fetch: Fetch, label: str) -> Mapping[str, Any]:
    try:
        payload = json.loads(ungzip(fetch(url, None)))
    except (ValueError, TypeError, OSError) as exc:
        raise directdl.DirectError(f"could not read {label}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise directdl.DirectError(f"{label} response is not an object")
    if payload.get("retcode") != 0:
        raise directdl.DirectError(
            f"{label} API error: {payload.get('message', 'unknown')}"
        )
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise directdl.DirectError(f"{label} response has no data")
    return data


def _items(value: Any, label: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(x, Mapping) for x in value):
        raise directdl.DirectError(f"hoyo {label} is not a list")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise directdl.DirectError(f"hoyo package has no {label}")
    return value


def _url(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("https://"):
        raise directdl.DirectError(f"hoyo URL is not https: {value!r}")
    return value


def _size(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise directdl.DirectError(f"invalid hoyo package size: {value!r}") from exc


def _stat_size(value: Any) -> int:
    """A size the publisher may leave out (0 when absent or unusable)."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _optional_size(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise directdl.DirectError(f"invalid hoyo package size: {value!r}")
    size = _size(value)
    if size < 0:
        raise directdl.DirectError(f"invalid hoyo package size: {value!r}")
    return size

