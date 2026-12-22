# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Shared source for games on Kuro's launcher platform (Wuthering Waves, Punishing: Gray Raven).

Both publish ``launcher/game/<gameId>/<appId>_<token>/index.json``: the CDN roots plus
the current ``indexFile``, a per-file list with md5 and size. Files are plain objects, so
the plan is an ordinary file list and ``directdl`` checks and downloads it like any other.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from .. import directdl, kurotokens
from ..directdl import require_https
from . import Fetch, default_fetch, ungzip

_TOKEN_RE = re.compile(r"[A-Za-z0-9]{8,64}")
#: ``Plan.extra`` key carrying the live byte size declared in ``config.size`` (#2081).
INDEX_SIZE_KEY = "index_size"


def _json(data: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(ungzip(data))
    except (ValueError, OSError) as exc:
        raise directdl.DirectError(f"{what} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise directdl.DirectError(f"{what} is not a JSON object")
    return value


def _patch_extra(root: str, configs: dict[str, Any]) -> dict[str, Any]:
    """What :mod:`kuropatch` needs later: the CDN root and each pack's patch list (#1252)."""
    from ..kuropatch import EXTRA_KEY

    packs = {name: [c for c in value if isinstance(c, dict)]
             for name, value in configs.items() if isinstance(value, list)}
    return {EXTRA_KEY: {"root": root, "packs": packs}} if packs else {}




def config_size(config: Mapping[str, Any]) -> int | None:
    """Positive byte size declared in a Kuro ``config`` object, or ``None`` (#2081)."""
    raw = config.get("size")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def ordered_cdns(cdns: Any) -> tuple[str, ...]:
    """Order Kuro's ``cdnList`` by priority ``P`` descending, highest first (#2081).

    Ties preserve the publisher's order; duplicate URLs keep their highest-``P`` position.
    """
    if not isinstance(cdns, (list, tuple)) or not cdns:
        raise directdl.DirectError("index is missing a valid CDN list")
    entries: list[tuple[int, str]] = []
    for item in cdns:
        if not isinstance(item, Mapping) or "P" not in item or "url" not in item:
            raise directdl.DirectError("index is missing a valid CDN list")
        priority = item["P"]
        if isinstance(priority, bool):
            raise directdl.DirectError("index is missing a valid CDN list")
        try:
            score = int(priority)
        except (TypeError, ValueError) as exc:
            raise directdl.DirectError("index is missing a valid CDN list") from exc
        entries.append((score, require_https(str(item["url"]))))
    entries.sort(key=lambda pair: pair[0], reverse=True)
    seen: set[str] = set()
    ordered: list[str] = []
    for _score, url in entries:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return tuple(ordered)


def _cdn_roots(
    index: dict[str, Any], block: dict[str, Any] | None = None
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        if block is None:
            default = index["default"]
            cdns = default["cdnList"]
            config = default["config"]
        else:
            config = block["config"]
            cdns = block["cdnList"] if "cdnList" in block else index["default"]["cdnList"]
    except (KeyError, TypeError, ValueError) as exc:
        raise directdl.DirectError("index is missing the CDN list or config") from exc
    if not isinstance(config, dict):
        raise directdl.DirectError("index config is not an object")
    return config, ordered_cdns(cdns)


def _mirrors(roots: tuple[str, ...], used: str, rel: str) -> tuple[str, ...]:
    """The same object on every other CDN of the list, in priority order (#2081, #2118).

    The download falls over to them per file when ``used`` stops answering.
    """
    return tuple(require_https(root + rel) for root in roots if root != used)


def _parse_chunks(item: Mapping[str, Any], file_size: int) -> tuple[directdl.FileChunk, ...]:
    """Parse Kuro's ``chunkInfos`` (inclusive byte ranges + md5) for per-chunk repair (#2117).

    Returns ``()`` when absent or incomplete/malformed so the download uses the whole-file path.
    """
    raw = item.get("chunkInfos")
    if not isinstance(raw, list) or not raw or file_size <= 0:
        return ()
    parsed: list[directdl.FileChunk] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            return ()
        raw_start = entry.get("start")
        raw_end = entry.get("end")
        raw_md5 = entry.get("md5")
        if isinstance(raw_start, bool) or isinstance(raw_end, bool) or not isinstance(raw_md5, str):
            return ()
        try:
            start = int(raw_start)
            end = int(raw_end)
        except (TypeError, ValueError):
            return ()
        parsed.append(directdl.FileChunk(start=start, end=end, md5=raw_md5.lower()))
    return directdl._valid_chunks(tuple(parsed), file_size) or ()


def _fetch_manifest(
    fetch: Fetch, roots: tuple[str, ...], index_file: str
) -> tuple[dict[str, Any], str]:
    """Fetch an ``indexFile`` across ``roots`` in priority order, failing over on error (#2081)."""
    quoted = quote(index_file, safe="/")
    last: directdl.DirectError | None = None
    for root in roots:
        list_url = require_https(root + quoted)
        try:
            return _json(fetch(list_url, None), "indexFile"), root
        except directdl.DirectError as exc:
            last = exc
    if last is None:  # pragma: no cover - roots is always non-empty
        raise directdl.DirectError("index is missing a valid CDN list")
    raise last


def resolve_size(
    index_url: str,
    *,
    fetch: Fetch | None = None,
    predownload: bool = False,
) -> int | None:
    """Read live ``config.size`` from Kuro's ``index.json`` without ``indexFile`` (#2081)."""
    fetch = fetch or default_fetch
    index = _json(fetch(index_url, None), "index")
    block = index.get("predownload") if predownload else None
    if predownload and not isinstance(block, dict):
        return None
    config, _roots = _cdn_roots(index, block if isinstance(block, dict) else None)
    return config_size(config)


def _index_url(group: str, prefix: str, token: str) -> str:
    if not _TOKEN_RE.fullmatch(token or ""):
        raise directdl.DirectError("the Kuro token must be letters and digits only")
    return (
        "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/"
        f"{group}/{prefix}_{token}/index.json"
    )


def resolve_with_tokens(
    *,
    game_tag: str,
    group: str,
    prefix: str,
    builtin: str,
    token: str | None,
    exe: str,
    fetch: Fetch | None,
    refused_hint: str,
    predownload: bool = False,
) -> directdl.Plan | None:
    """Plan for a Kuro game, trying the profile token, then published, then builtin.

    An explicit ``token`` is the only candidate. The published token is only
    consulted in the real runtime (``fetch`` is ``None``); an injected fetch is
    a test and stays offline.
    """
    if token:
        candidates = [token]
    elif fetch is None:
        candidates = []
        published = kurotokens.published(game_tag)
        if published:
            candidates.append(published)
        if builtin not in candidates:
            candidates.append(builtin)
    else:
        candidates = [builtin]

    last: directdl.DirectError | None = None
    for candidate in candidates:
        url = _index_url(group, prefix, candidate)
        try:
            return resolve_game(
                url,
                game_tag=game_tag,
                exe=exe,
                fetch=fetch,
                refused_hint=refused_hint,
                predownload=predownload,
            )
        except directdl.DirectError as exc:
            last = exc
    if fetch is None and not token:
        # Every known token was refused: the index may have rotated it within the cache's
        # lifetime, so ask it once more, ignoring the cache.
        fresh = kurotokens.published(game_tag, refresh=True)
        if fresh and fresh not in candidates:
            try:
                return resolve_game(
                    _index_url(group, prefix, fresh),
                    game_tag=game_tag,
                    exe=exe,
                    fetch=fetch,
                    refused_hint=refused_hint,
                    predownload=predownload,
                )
            except directdl.DirectError as exc:
                last = exc
    if last is None:  # pragma: no cover - candidates is never empty
        raise directdl.DirectError(refused_hint)
    raise last


def resolve_game(
    index_url: str,
    *,
    game_tag: str,
    exe: str,
    fetch: Fetch | None = None,
    refused_hint: str = "",
    predownload: bool = False,
) -> directdl.Plan | None:
    """Plan for a Kuro launcher-platform game from its ``index.json`` URL.

    The index names the CDN roots and the current ``indexFile``, a list of
    ``{dest, md5, size}``; every file is a plain object under ``baseUrl``. A refused
    index raises :class:`directdl.DirectError` carrying ``refused_hint``.
    """
    fetch = fetch or default_fetch
    try:
        raw = fetch(index_url, None)
    except directdl.DirectError as exc:
        raise directdl.DirectError(f"{exc}. {refused_hint}".strip()) from exc
    index = _json(raw, "index")
    block = index.get("predownload") if predownload else None
    if predownload and not isinstance(block, dict):
        return None
    config, roots = _cdn_roots(index, block if isinstance(block, dict) else None)

    try:
        version = str(config["version"])
        base_url = str(config["baseUrl"])
        index_file = str(config["indexFile"])
    except KeyError as exc:
        raise directdl.DirectError(f"index config is missing {exc.args[0]!r}") from exc

    manifest, root = _fetch_manifest(fetch, roots, index_file)

    resources = manifest.get("resource")
    if not isinstance(resources, list):
        raise directdl.DirectError("indexFile is missing its resource list")

    files: list[directdl.RemoteFile] = []
    for item in resources:
        if not isinstance(item, dict):
            raise directdl.DirectError("indexFile resource entry is not an object")
        try:
            path = directdl.safe_relative_path(item["dest"])
            md5 = str(item["md5"])
            size = int(item["size"])
        except KeyError as exc:
            raise directdl.DirectError(f"resource is missing {exc.args[0]!r}") from exc
        except (TypeError, ValueError) as exc:
            raise directdl.DirectError("resource has an invalid size") from exc
        rel = quote(base_url + path, safe="/")
        url = require_https(root + rel)
        files.append(
            directdl.RemoteFile(
                path=path,
                url=url,
                size=size,
                md5=md5,
                mirrors=_mirrors(roots, root, rel),
                chunks=_parse_chunks(item, size),
            )
        )

    extra = _patch_extra(root, {"": config.get("patchConfig")})
    declared_size = config_size(config)
    if declared_size is not None:
        extra[INDEX_SIZE_KEY] = declared_size

    return directdl.Plan(
        game_tag=game_tag,
        version=version,
        files=tuple(files),
        exe=exe,
        extra=extra,
    )


def _bundle_files(
    fetch: Fetch,
    roots: tuple[str, ...],
    names: list[Any],
    packs: dict[str, Any],
    *,
    game_tag: str,
    exe: str,
) -> directdl.Plan:
    """Read every pack's file list and build the plan for the named packs."""
    files: list[directdl.RemoteFile] = []
    seen: set[str] = set()
    pack_versions: list[tuple[str, str]] = []
    patch_configs: dict[str, Any] = {}
    active_root = roots[0]
    for name in names:
        pack = packs.get(name)
        if not isinstance(pack, dict):
            raise directdl.DirectError(f"the bundle needs pack {name!r}, which the index lacks")
        try:
            base_url = str(pack["baseUrl"])
            index_file = str(pack["indexFile"])
        except KeyError as exc:
            raise directdl.DirectError(f"pack {name!r} is missing {exc.args[0]!r}") from exc
        pack_versions.append((str(name), str(pack.get("version") or "")))
        patch_configs[str(name)] = pack.get("patchConfig")
        manifest, pack_root = _fetch_manifest(fetch, roots, index_file)
        active_root = pack_root
        resources = manifest.get("resource")
        if not isinstance(resources, list):
            raise directdl.DirectError(f"pack {name!r} is missing its resource list")
        if not resources:
            # Its files would count as dropped, or as current without being fetched.
            raise directdl.DirectError(f"pack {name!r} lists no files")
        for item in resources:
            if not isinstance(item, dict):
                raise directdl.DirectError("indexFile resource entry is not an object")
            try:
                path = directdl.safe_relative_path(item["dest"])
                md5 = str(item["md5"])
                size = int(item["size"])
            except KeyError as exc:
                raise directdl.DirectError(f"resource is missing {exc.args[0]!r}") from exc
            except (TypeError, ValueError) as exc:
                raise directdl.DirectError("resource has an invalid size") from exc
            if path in seen:
                raise directdl.DirectError(f"{path} is listed in more than one pack")
            seen.add(path)
            rel = quote(base_url + path, safe="/")
            url = require_https(pack_root + rel)
            files.append(
                directdl.RemoteFile(
                    path=path,
                    url=url,
                    size=size,
                    md5=md5,
                    mirrors=_mirrors(roots, pack_root, rel),
                    chunks=_parse_chunks(item, size),
                )
            )

    # The first pack's version is the plan's; a pack that moved on its own is added, so a
    # tier pack updated alone is seen as an update too (#905). Equal versions stay plain.
    version = pack_versions[0][1] if pack_versions else ""
    moved = [f"{n}-{v}" for n, v in pack_versions[1:] if v != version]
    if moved:
        version += "+" + "+".join(moved)
    return directdl.Plan(
        game_tag=game_tag, version=version, files=tuple(files), exe=exe,
        extra=_patch_extra(active_root, patch_configs),
    )


def _bundle_names(bundles: Any, tier: str) -> list[Any]:
    """The pack names of the tier's bundle (matched case-insensitively)."""
    if not isinstance(bundles, dict) or not bundles:
        raise directdl.DirectError("index packs or bundles are not objects")
    wanted = str(tier or "").strip().lower()
    bundle = next((b for name, b in bundles.items() if name.lower() == wanted), None)
    if not isinstance(bundle, dict):
        raise directdl.DirectError(
            f"no {tier!r} resource quality in the index (it offers: {', '.join(bundles)})"
        )
    names = bundle.get("resourcePacks")
    if not isinstance(names, list) or not names:
        raise directdl.DirectError("the bundle names no packs")
    return names


def resolve_bundle(
    index_url: str,
    *,
    game_tag: str,
    exe: str,
    tier: str,
    fetch: Fetch | None = None,
    refused_hint: str = "",
    predownload: bool = False,
) -> directdl.Plan | None:
    """Plan for one resource tier of a game on Kuro's bundle index (launcher 3.0 and newer).

    The index lists ``resourcePacks`` (each with its own ``indexFile`` and ``baseUrl``) and
    ``bundles`` (a tier such as SD, HD or UHD is a list of pack names, always the shared
    ``common`` pack plus one tier pack). The plan is every pack of the chosen bundle together.
    With ``predownload`` the next version is read from the index's ``predownload`` block.
    """
    fetch = fetch or default_fetch
    try:
        raw = fetch(index_url, None)
    except directdl.DirectError as exc:
        raise directdl.DirectError(f"{exc}. {refused_hint}".strip()) from exc
    index = _json(raw, "index")
    block = index.get("predownload") if predownload else None
    if predownload and (not isinstance(block, dict) or not block):
        return None
    try:
        source: dict[str, Any] = block if isinstance(block, dict) else index
        cdns = source["cdnList"] if "cdnList" in source else index["cdnList"]
        packs = source["resourcePacks"]
    except (KeyError, TypeError, ValueError) as exc:
        raise directdl.DirectError("index is missing the CDN list, packs or bundles") from exc
    roots = ordered_cdns(cdns)
    if not isinstance(packs, dict):
        raise directdl.DirectError("index packs or bundles are not objects")

    if predownload:
        names: list[Any] | None = None
        levels = block.get("resourceLevels") if isinstance(block, dict) else None
        if isinstance(levels, dict):
            wanted = str(tier or "").strip().lower()
            level = next(
                (value for name, value in levels.items() if name.lower() == wanted), None
            )
            if isinstance(level, dict):
                candidate = level.get("resourcePacks")
                if isinstance(candidate, list) and candidate:
                    names = candidate
        if names is None:
            try:
                bundles = index["bundles"]
            except KeyError as exc:
                raise directdl.DirectError(
                    "index is missing the CDN list, packs or bundles"
                ) from exc
            names = _bundle_names(bundles, tier)
    else:
        try:
            bundles = index["bundles"]
        except KeyError as exc:
            raise directdl.DirectError("index is missing the CDN list, packs or bundles") from exc
        names = _bundle_names(bundles, tier)

    return _bundle_files(fetch, roots, names, packs, game_tag=game_tag, exe=exe)
