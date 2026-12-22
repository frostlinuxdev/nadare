# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for hoyo."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .. import atomicfile, directdl, hoyovoices, paths, sophon
from ..events import Cancelled
from . import Fetch, default_fetch, ungzip

log = logging.getLogger(__name__)

#: Games that ship as Sophon chunk manifests, keyed by their branch API game id.
_SOPHON_GAME_IDS: dict[str, str] = {
    "hk4e_global": "gopR6Cufr3",
    "nap_global": "U5hbdsT9W7",
    "hkrpg_global": "4ziysqXOQ8",
    "bh3_global": "5TIVvvcwtM",
    "hyg_global": "viiywh5G2H",
}

#: Manifest fields beyond ``game``, per game. ``"audio"`` means the chosen languages;
#: other names are literal fields (Hi3's assets are one ``asb`` manifest, not audio).
_SOPHON_EXTRA_MANIFESTS: dict[str, tuple[str, ...]] = {
    "hk4e_global": ("audio",),
    "nap_global": ("audio",),
    "hkrpg_global": ("audio",),
    "bh3_global": ("asb",),
    "hyg_global": ("audio",),
}

#: Games whose build lists content packages (#2197): story chapters and cutscene videos, each
#: one manifest whose ``matching_field`` is a number. The game downloads them itself on the
#: first run unless they are in place; it accepts the ones Nadare installs.
_CONTENT_PACK_GAMES = frozenset({"nap_global"})

_BRANCHES_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D="
)
_BUILD_URL = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch={branch}&package_id={package_id}&password={password}"
)
#: The per-file diffs from each version in the branch's ``diff_tags`` (#1937). The endpoint only
#: answers POST (GET is 405); it reads nothing but the query.
_PATCH_URL = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getPatchBuild"
    "?branch={branch}&package_id={package_id}&password={password}"
)
_CONFIGS_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameConfigs"
    "?launcher_id=VYTpXlbWo8"
)
_DEPRECATED_FILES_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameDeprecatedFileConfigs"
    "?launcher_id=VYTpXlbWo8&game_id="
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
    "hyg_global": ("petit-planet", "PetitPlanet.exe"),
}


def _voices(biz: str, language: str, languages: Iterable[str] | str | None) -> tuple[str, ...]:
    """The voice languages a plan for ``biz`` fetches, refusing an empty set (#1946).

    ``languages`` is the profile's set; without one, ``language`` alone (the old argument).
    """
    if languages is None:
        voices = hoyovoices.chosen([language])
    else:
        voices = hoyovoices.chosen(list(languages) if not isinstance(languages, str) else languages)
    if not voices and "audio" in _SOPHON_EXTRA_MANIFESTS.get(biz, ()):
        raise directdl.DirectError(
            "no voice language chosen: pick at least one in this game's settings"
        )
    return voices


def resolve(
    biz: str,
    fetch: Fetch | None = None,
    language: str = "en-us",
    languages: Iterable[str] | str | None = None,
    post: Callable[[str], bytes] | None = None,
    content_packs: bool = True,
) -> directdl.Plan:
    """Return the latest full download plan for ``biz``, with one voice pack per language.

    ``content_packs`` (ZZZ only, #2197) adds the game's content packages; off, the game
    downloads them itself on the first run.

    ``post`` asks the patch build (#1937); without it, the live endpoint is used only when
    ``fetch`` is the live one too, so a plan made from test replies never reaches the network.
    """
    # Every title ships as Sophon chunk manifests; the frozen getGamePackages API is not read
    # (#1971).
    if biz not in _SOPHON_GAME_IDS:
        raise directdl.DirectError(f"unknown hoyo biz: {biz}")
    if post is None and fetch is None:
        post = _default_post
    return _sophon_plan(
        biz, fetch, _voices(biz, language, languages), post=post, content_packs=content_packs
    )


def _default_post(url: str) -> bytes:
    from . import post_fetch

    # A read-only query, so a retry after the request was sent is safe.
    return post_fetch(url, b"", idempotent=True)


def resolve_predownload(
    biz: str,
    fetch: Fetch | None = None,
    language: str = "en-us",
    languages: Iterable[str] | str | None = None,
    content_packs: bool = True,
) -> directdl.Plan | None:
    """The plan for the next version when the publisher offers one, else ``None``."""
    if biz not in _SOPHON_GAME_IDS:
        return None
    voices = _voices(biz, language, languages)
    active_fetch = fetch or default_fetch
    branches = _branches(biz, active_fetch)
    if not branches:
        return None
    row = _branch_row(biz, branches)
    main = row.get("main")
    pre = row.get("pre_download")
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
        voices,
        branch_key="pre_download",
        branch_name=branch_name,
        branches=branches,
        content_packs=content_packs,
    )


def _sophon_plan(
    biz: str,
    fetch: Fetch | None,
    languages: tuple[str, ...],
    branch_key: str = "main",
    branch_name: str = "main",
    branches: list[Mapping[str, Any]] | None = None,
    post: Callable[[str], bytes] | None = None,
    content_packs: bool = False,
) -> directdl.Plan:
    """Build a plan from the live Sophon chunk manifests for ``biz``.

    ``branch_key`` names the object in the branch reply (``main`` or ``pre_download``);
    ``branch_name`` is the branch the getBuild endpoint is asked for; ``branches`` is the
    branch list when the caller already read it.
    """
    active_fetch = fetch or default_fetch
    game_tag, exe = _TITLES[biz]
    if branches is None:
        branches = _branches(biz, active_fetch)
    if not branches:
        raise directdl.DirectError(f"no hoyo branch for {biz}")
    selected = _branch_row(biz, branches).get(branch_key)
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
        active_fetch,
        "hoyo builds",
    )
    manifests = _items(build.get("manifests"), "manifests")
    extra_fields = _SOPHON_EXTRA_MANIFESTS[biz]
    game_entry: Mapping[str, Any] | None = None
    #: Wanted field name (a language, or a literal field such as Hi3's ``asb``) -> every
    #: manifest of it, keyed by ``matching_field``. A language can be split over several
    #: manifests: ZZZ 3.4.0 names its chapter voice packs ``en-us-10100``, ``en-us-10101``, ...
    #: and keeps only the shared files in ``en-us``.
    wanted: list[str] = []
    for required in extra_fields:
        wanted.extend(languages if required == "audio" else (required,))
    extra_entries: dict[str, dict[str, Mapping[str, Any]]] = {}
    pack_entries: dict[str, Mapping[str, Any]] = {}
    with_packs = content_packs and biz in _CONTENT_PACK_GAMES
    for entry in manifests:
        field = entry.get("matching_field")
        if field == "game" and game_entry is None:
            game_entry = entry
            continue
        if not isinstance(field, str):
            continue
        if field.isdigit() and field.isascii():
            if with_packs:
                pack_entries.setdefault(field, entry)
            continue
        for name in wanted:
            audio = name in hoyovoices.LIST_NAMES
            if field == name or (audio and field.startswith(f"{name}-")):
                extra_entries.setdefault(name, {}).setdefault(field, entry)
                break
    if game_entry is None:
        raise directdl.DirectError(f"no hoyo game manifest for {biz}")
    for name in wanted:
        if name not in extra_entries.get(name, {}):
            if name in hoyovoices.LIST_NAMES:
                raise directdl.DirectError(f"no hoyo audio manifest for language {name}")
            raise directdl.DirectError(f"no hoyo {name} manifest for {biz}")

    def previous(field: str, suffix: str) -> Any:
        # Only an update of the live build reads an older one; a predownload never does.
        if branch_key != "main":
            return None
        build_url = _BUILD_URL.format(
            branch=branch_name, package_id=package_id, password=password
        )
        return _previous_lookup(build_url, active_fetch, game_tag, version, field, suffix)

    raw_tags = selected.get("diff_tags")
    diff_tags = frozenset(
        tag for tag in (raw_tags if isinstance(raw_tags, list) else ()) if isinstance(tag, str)
    )
    patch_reply: dict[str, Any] = {}

    def patch_build() -> Mapping[str, Any]:
        # One getPatchBuild reply holds every package's patch manifest.
        # A failure is kept too, so one timeout is not paid again per package (#2260).
        if "error" in patch_reply:
            raise patch_reply["error"]
        if "data" not in patch_reply:
            assert post is not None
            url = _PATCH_URL.format(branch=branch_name, package_id=package_id, password=password)
            try:
                patch_reply["data"] = _reply(post(url), "hoyo patch builds")
            except Exception as exc:
                patch_reply["error"] = exc
                raise
        return patch_reply["data"]

    def patch(field: str, suffix: str) -> Any:
        # Only the live build has diffs from installed versions, and only for diff_tags.
        if branch_key != "main" or post is None or not diff_tags:
            return None
        return _patch_lookup(patch_build, game_tag, version, diff_tags, field, suffix)

    packages = [
        _sophon_package(
            game_entry,
            f"{game_tag}-{version}",
            _supersedes(game_tag, None),
            previous("game", ""),
            patch("game", ""),
        )
    ]
    for field in sorted(pack_entries, key=int):
        packages.append(
            _sophon_package(
                pack_entries[field],
                f"{game_tag}-{version}-pack-{field}",
                _supersedes(game_tag, None, extra=f"pack-{field}"),
                previous(field, f"-pack-{field}"),
                patch(field, f"-pack-{field}"),
            )
        )
    for name in wanted:
        entries = extra_entries[name]
        audio = name in hoyovoices.LIST_NAMES
        # The split packs go before the base one: when the installed version kept a single
        # receipt for the whole language, each pack's own receipt then protects the files
        # the base manifest no longer lists, rather than the base pack pruning them first.
        for field in sorted(field for field in entries if field != name):
            packages.append(
                _sophon_package(
                    entries[field],
                    f"{game_tag}-{version}-audio-{field}",
                    _supersedes(game_tag, field),
                    previous(field, f"-audio-{field}"),
                    patch(field, f"-audio-{field}"),
                )
            )
        suffix = f"-audio-{name}" if audio else f"-{name}"
        if audio:
            supersedes = _supersedes(game_tag, name)
        else:
            supersedes = _supersedes(game_tag, None, extra=name)
        packages.append(
            _sophon_package(
                entries[name],
                f"{game_tag}-{version}{suffix}",
                supersedes,
                previous(name, suffix),
                patch(name, suffix),
            )
        )
    post_sync: (
        Callable[[directdl.Plan, Path, frozenset[str], Callable[[str], None]], None] | None
    ) = None
    if branch_key == "main":
        main_package_name = packages[0].name

        def _post_sync(
            synced_plan: directdl.Plan,
            root: Path,
            installed: frozenset[str],
            log_line: Callable[[str], None],
        ) -> None:
            # Only prune when the synced plan contains the game's main package
            # (not a voice-only slice such as #1946).
            if not any(pkg.name == main_package_name for pkg in synced_plan.sophon):
                return
            prune_deprecated_files(
                biz, root, protected=installed, fetch=fetch, log_line=log_line
            )

        post_sync = _post_sync

    retire = ""
    if "audio" in extra_fields:
        retire = _dropped_voices(game_tag, languages)
    return directdl.Plan(
        game_tag=game_tag,
        version=version,
        archives=(),
        exe=exe,
        sophon=tuple(packages),
        post_sync=post_sync,
        retire_sophon=retire,
    )


def _dropped_voices(game_tag: str, languages: tuple[str, ...]) -> str:
    """A pattern for the voice packs of every language not in ``languages`` (#1946).

    After a sync, a package whose receipt matches it is removed: the player dropped that
    language. ``""`` when every language is chosen.
    """
    dropped = [code for code in hoyovoices.LANGUAGES if code not in languages]
    if not dropped:
        return ""
    names = "|".join(re.escape(code) for code in dropped)
    return rf"{re.escape(game_tag)}-[^-/]+-audio-(?:{names})(?:-.+)?"


def _branches(biz: str, fetch: Fetch) -> list[Mapping[str, Any]]:
    branch = _load_from(_BRANCHES_URL + _SOPHON_GAME_IDS[biz], fetch, "hoyo branches")
    return _items(branch.get("game_branches"), "game_branches")


def _branch_row(biz: str, branches: list[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The one row of ``branches`` that is ``biz``.

    A reply can hold several games. A row without a game is taken only when it is the sole one.
    """
    wanted = _SOPHON_GAME_IDS[biz]
    unnamed = []
    for row in branches:
        game = row.get("game")
        found = game.get("id") if isinstance(game, Mapping) else None
        if found == wanted:
            return row
        if found is None:
            unnamed.append(row)
    if len(branches) == 1 and unnamed:
        return unnamed[0]
    raise directdl.DirectError(f"the hoyo branch list does not name {biz}")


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
        raw = atomicfile.read_regular_bytes(
            Path(install_dir) / relative, max_bytes=_MAX_BLACKLIST_BYTES
        )
    except OSError:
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


# ------------------------------------------------- HoYoPlay's obsolete-file list (#1971)
def deprecated_files(biz: str, fetch: Fetch | None = None) -> tuple[str, ...]:
    """Obsolete file paths HoYoPlay's ``getGameDeprecatedFileConfigs`` lists for ``biz`` (#1971)."""
    game_id = _SOPHON_GAME_IDS.get(biz)
    if game_id is None:
        return ()
    data = _load_from(
        _DEPRECATED_FILES_URL + game_id,
        fetch or default_fetch,
        "hoyo deprecated files",
    )
    names: list[str] = []
    seen: set[str] = set()
    for config in _items(
        data.get("deprecated_file_configs"), "deprecated_file_configs"
    ):
        game = config.get("game")
        if not isinstance(game, Mapping) or game.get("id") != game_id:
            continue
        entries = config.get("deprecated_files")
        if entries is None:
            continue
        for entry in _items(entries, "deprecated_files"):
            name = entry.get("name")
            if isinstance(name, str) and name.strip() and name not in seen:
                seen.add(name)
                names.append(name)
    return tuple(names)


def _safe_obsolete_file(root: Path, root_real: Path, relative: str) -> Path | None:
    """Return ``root / relative`` when every segment stays inside ``root`` and the target
    is a regular file (never a symlink or folder), else ``None`` (#1971).
    """
    parts = relative.split("/")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                return None
        elif not stat.S_ISREG(info.st_mode):
            return None
    try:
        parent_real = Path(os.path.realpath(current.parent))
        target_real = Path(os.path.realpath(current))
    except OSError:
        return None
    if not paths.inside(parent_real, root_real):
        return None
    if target_real == root_real or not paths.inside(target_real, root_real):
        return None
    return current


def prune_deprecated_files(
    biz: str,
    install_dir: Path | str,
    *,
    protected: Iterable[str] = (),
    fetch: Fetch | None = None,
    log_line: Callable[[str], None] | None = None,
) -> list[str]:
    """Fetch HoYoPlay's obsolete-file list for ``biz`` and delete matching regular files (#1971).

    Never fails the install: a fetch error, bad JSON, or filesystem error is logged and skipped.
    """
    game_tag = _TITLES[biz][0] if biz in _TITLES else biz
    if not install_dir:
        return []
    root = Path(install_dir)
    receipts = sophon.all_owned_files(root)
    if not receipts.certain:
        message = f"{game_tag}: skipped obsolete-file cleanup ({receipts.reason})"
        log.warning(message)
        if log_line is not None:
            log_line(message)
        return []
    try:
        candidates = deprecated_files(biz, fetch=fetch)
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - obsolete-file cleanup never fails an install
        message = f"{game_tag}: could not check obsolete files ({exc})"
        log.debug(message)
        if log_line is not None:
            log_line(message)
        return []
    if not candidates:
        return []
    try:
        root_real = Path(os.path.realpath(root))
    except OSError:
        return []
    protected_lower = {
        (_game_relative(p) or p.replace("\\", "/")).lower()
        for p in (*protected, *receipts.paths)
    }
    removed: list[str] = []
    for raw in candidates:
        relative = _game_relative(raw)
        if relative is None or relative.lower() in protected_lower:
            continue
        target = _safe_obsolete_file(root, root_real, relative)
        if target is None:
            continue
        try:
            target.unlink()
        except OSError as exc:
            log.debug("%s: could not remove obsolete file %s: %s", game_tag, relative, exc)
            continue
        removed.append(relative)
    if removed:
        message = (
            f"{game_tag}: removed {len(removed)} obsolete file(s): "
            f"{', '.join(removed)}"
        )
        log.info(message)
        if log_line is not None:
            log_line(message)
    return removed


#: The only compression the Sophon reader decodes (zstd); anything else is a format change.
_ZSTD = 1


#: An installed version, as read back from a package name; never a path or a query.
_PREVIOUS_TAG = re.compile(r"[0-9A-Za-z][0-9A-Za-z._]{0,31}")


def _previous_lookup(
    build_url: str, fetch: Fetch, game_tag: str, version: str, field: str, suffix: str
) -> Any:
    """``SophonPackage.previous`` for one package: its build at an installed version (#1964).

    The name is an installed ledger's, ``<game>-<version><suffix>``. The publisher still serves
    earlier builds by ``tag``, and the same ``matching_field`` names the same package in them.
    Nothing is fetched until a sync asks, and only for a name of this very package.
    """

    def previous(name: str) -> Any:
        tag = _installed_tag(name, game_tag, version, suffix)
        if tag is None:
            return None
        build = _load_from(
            f"{build_url}&tag={urllib.parse.quote(tag, safe='')}", fetch, "hoyo builds"
        )
        for entry in _items(build.get("manifests"), "manifests"):
            if entry.get("matching_field") == field:
                return _sophon_package(entry, name)
        return None

    return previous


def _installed_tag(name: str, game_tag: str, version: str, suffix: str) -> str | None:
    """The version in an installed ledger's name ``<game>-<version><suffix>``, when safe."""
    prefix = f"{game_tag}-"
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    tag = name[len(prefix) : len(name) - len(suffix)]
    if tag == version or not _PREVIOUS_TAG.fullmatch(tag):
        return None
    return tag


def _patch_lookup(
    patch_build: Callable[[], Mapping[str, Any]],
    game_tag: str,
    version: str,
    diff_tags: frozenset[str],
    field: str,
    suffix: str,
) -> Any:
    """``SophonPackage.patch`` for one package: its diffs from an installed version (#1937).

    Only a version the branch lists in ``diff_tags`` has diffs, so nothing is asked for any
    other; the same ``matching_field`` names the same package in the patch build.
    """

    def patch(name: str) -> Any:
        tag = _installed_tag(name, game_tag, version, suffix)
        if tag is None or tag not in diff_tags:
            return None
        for entry in _items(patch_build().get("manifests"), "patch manifests"):
            if entry.get("matching_field") == field:
                return _patch_source(entry, name, tag)
        return None

    return patch


def _patch_source(entry: Mapping[str, Any], name: str, tag: str) -> Any:
    from ..sophon import PatchSource

    manifest = entry.get("manifest")
    manifest_download = entry.get("manifest_download")
    diff_download = entry.get("diff_download")
    if not all(
        isinstance(value, Mapping) for value in (manifest, manifest_download, diff_download)
    ):
        raise directdl.DirectError(f"hoyo patch manifest {name} is incomplete")
    if manifest_download.get("encryption") != 0 or diff_download.get("encryption", 0) != 0:
        raise directdl.DirectError(f"hoyo patch manifest {name} is encrypted")
    compression = manifest_download.get("compression")
    if isinstance(compression, bool) or compression != _ZSTD:
        raise directdl.DirectError(
            f"hoyo patch manifest {name} is compressed in an unknown way ({compression!r})"
        )
    manifest_id = _text(manifest.get("id"), "patch manifest id")
    suffix = manifest_download.get("url_suffix") or ""
    diff_suffix = diff_download.get("url_suffix") or ""
    checksum = manifest.get("checksum") or ""
    if not all(isinstance(value, str) for value in (suffix, diff_suffix, checksum)):
        raise directdl.DirectError(f"invalid hoyo patch manifest for {name}")
    prefix = _url(manifest_download.get("url_prefix")).rstrip("/")
    return PatchSource(
        tag=tag,
        manifest_url=f"{prefix}/{manifest_id}{suffix}",
        manifest_md5=checksum.strip(),
        diff_url=_url(diff_download.get("url_prefix")).rstrip("/"),
        diff_suffix=diff_suffix,
        download_bytes=_tag_size(entry.get("stats"), tag),
    )


def _tag_size(stats: Any, tag: str) -> int:
    """``stats[tag].compressed_size`` of a patch manifest as a whole number of bytes, else 0."""
    entry = stats.get(tag) if isinstance(stats, Mapping) else None
    value = entry.get("compressed_size") if isinstance(entry, Mapping) else None
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return 0


def _sophon_package(
    entry: Mapping[str, Any],
    name: str,
    supersedes: str = "",
    previous: Any = None,
    patch: Any = None,
) -> Any:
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
    if "/" in name:
        # The name is a record file in .nadare (sophon-<name>.files); a folder in it would hide
        # the record from the ownership check (#2232).
        raise directdl.DirectError(f"invalid hoyo package name: {name!r}")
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
        previous=previous,
        patch=patch,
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
        raw = fetch(url, None)
    except (ValueError, TypeError, OSError) as exc:
        raise directdl.DirectError(f"could not read {label}: {exc}") from exc
    return _reply(raw, label)


def _reply(raw: bytes, label: str) -> Mapping[str, Any]:
    try:
        payload = json.loads(ungzip(raw))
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

