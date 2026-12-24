# SPDX-License-Identifier: GPL-3.0-or-later
"""Game libraries, the way Steam has them: roots, a manifest per game, scan and adopt.

A library is a folder the user chose for games. Nadare only ever writes inside
``<library>/Nadare/<Game>/`` (as Steam only writes inside ``steamapps/``), so a library never
has to be empty, and removing one only forgets it: no file is touched, and adding it back is
always allowed. The default library is :func:`paths.profiles_dir`, where a game's folder is
``profiles/<name>/``; it is always there and cannot be removed.

Each game folder Nadare makes gets a small ``nadare-game.json`` (kind, title, and the install
folder and prefix RELATIVE to the game folder), so a library added back, or found again after
a lost config, shows which games it holds. That file is untrusted input: anyone can put one
there. Only catalog games (one profile per game) are adopted from it, never the generic
Wine, Steam or script kinds, which carry commands; every path must stay inside the game
folder, symlinks included.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    atomicfile,
    backends,
    flatpakfs,
    folderproof,
    fstype,
    location,
    pairedstorage,
    paths,
    prefixguard,
    relocate,
    storage,
)
from .config import MAX_PROFILE_NAME, valid_profile_name
from .directkinds import HELD_BACK_KINDS
from .paths import inside as _inside
from .paths import real as _real
from .profilenames import short_name

log = logging.getLogger(__name__)

NADARE_DIR = "Nadare"
MANIFEST_NAME = "nadare-game.json"
#: Where :func:`write_manifest` writes before the atomic replace; a kill can leave it behind.
MANIFEST_TMP_NAME = f".{MANIFEST_NAME}.tmp"
MANIFEST_SCHEMA = 1
#: Schema version for paired-storage half manifests (only relative paths inside that half, #2517).
MANIFEST_PAIRED_SCHEMA = 2
MANIFEST_MAX_BYTES = 16 * 1024
CONFIG_KEY = "libraries"

#: Manifest field -> profile key, for the folders a manifest may name.
_FOLDERS = {"install": "install_dir", "prefix": "prefix"}
_SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


class LibraryError(ValueError):
    """A library cannot be added or removed; the message is shown to the user."""


@dataclass(frozen=True)
class Manifest:
    game_dir: Path
    kind: str
    title: str
    install_dir: Path | None
    prefix: Path | None
    made_by_nadare: tuple[str, ...]
    version: str | None = None
    complete: bool = True
    install_id: str | None = None
    #: Paired-storage fields (#2517); None/empty for standard single-folder schema-1 manifests.
    role: str | None = None
    pair_id: str | None = None
    partner_dir: Path | None = None
    partner_install_id: str | None = None
    partner_made_by_nadare: tuple[str, ...] = ()
    needs_confirmation: bool = False


#: What :func:`scan` finds: a game on disk that no profile uses yet.
Candidate = Manifest


# ---- roots ------------------------------------------------------------------------------------


def default_root() -> Path:
    return _real(paths.profiles_dir())


def _stored(config) -> list[Any]:
    value = config.data.get(CONFIG_KEY)
    return value if isinstance(value, list) else []


def library_roots(config) -> list[Path]:
    """The default library first, then the ones the user added (damaged entries ignored)."""
    roots = [default_root()]
    for entry in _stored(config):
        if not isinstance(entry, Mapping):
            continue
        raw = entry.get("path")
        if not isinstance(raw, str) or not os.path.isabs(os.path.expanduser(raw)):
            continue
        if "\x00" in raw:
            log.warning("ignoring a library path with a NUL: %r", raw)
            continue
        if Path(os.path.expanduser(raw)).is_symlink():
            continue  # add_library stores resolved paths. The drive has been replaced.
        root = _real(raw)
        if root not in roots:
            roots.append(root)
    return roots


def install_libraries(config) -> list[tuple[Path, bool]]:
    """Library roots and whether they are Windows drives, Linux choices first (#2555)."""
    default = default_root()
    # The saved role can predate a remount. Check where the game would actually go.
    choices = [
        (root, fstype.is_windows_format(root if root == default else root / NADARE_DIR))
        for root in library_roots(config)
    ]
    return sorted(choices, key=lambda choice: choice[1])


def _unsafe_reason(root: Path) -> str:
    """The shared place rule (#1229); a library may be the top of a drive."""
    return prefixguard.place_reason(root, allow_drive_top=True)


#: Longest folder name made from a title: file systems stop at 255 bytes, and a second copy or
#: a move adds its own marks to the name.
MAX_FOLDER_BYTES = 200


def game_folder_name(title: str) -> str:
    """A game's folder name from its title, the same for Install and Move (#1229).

    Path and shell-hostile characters (``/ \\ : * ? " < > |``) become spaces, runs of spaces
    collapse, and leading/trailing spaces and dots go; an empty result is ``"game"``. A very
    long title is cut at :data:`MAX_FOLDER_BYTES` (never inside a character).
    """
    cleaned = "".join(" " if c in '/\\:*?"<>|' else c for c in str(title or ""))
    name = " ".join(cleaned.split()).strip(" .")[:MAX_FOLDER_BYTES]
    while len(name.encode("utf-8", "surrogatepass")) > MAX_FOLDER_BYTES:
        name = name[:-1]
    return name.strip(" .") or "game"


def display_path(root: str | os.PathLike[str]) -> str:
    """``root`` for showing: ``~/Games`` under home, the full path elsewhere."""
    path = Path(root)
    home = _real(Path.home())
    try:
        rest = path.relative_to(home)
    except ValueError:
        return str(path)
    return "~" if not rest.parts else f"~/{rest.as_posix()}"


def library_of(folder: str | os.PathLike[str]) -> Path:
    """The library a folder picked for a game means.

    Usually the folder itself (games go in ``<folder>/Nadare/<Game>``). The ``Nadare`` folder
    of a library means that library: picking where the games already are must not give
    ``<library>/Nadare/Nadare/<Game>``.
    """
    path = Path(os.path.normpath(os.path.expanduser(str(folder))))
    # Only when the parent may be a library: ``~/Nadare`` stays a library of its own (home
    # cannot be one), as it was.
    if path.name == NADARE_DIR and path.parent != path and not _unsafe_reason(_real(path.parent)):
        return path.parent
    return path


def library_root_for(game_dir: str | os.PathLike[str]) -> Path | None:
    """The library holding a game folder laid out as ``<library>/Nadare/<Game>``.

    A b21 game folder is ``<library>/Nadare/Nadare/<Game>``: both layouts mean the same
    library. ``~/Nadare/<Game>`` means ``~/Nadare`` because home cannot be a library.
    """
    path = Path(os.path.normpath(os.path.expanduser(str(game_dir))))
    parent = path.parent
    if parent.name != NADARE_DIR:
        return None
    root = parent
    while True:
        # Repeatedly apply the picked-folder rule so any run of ``Nadare`` folders folds up.
        nxt = library_of(root)
        if nxt == root:
            return root
        root = nxt


def library_of_game_dir(game_dir: str | os.PathLike[str]) -> Path | None:
    """The library a game folder belongs to, by its layout alone (resolved).

    ``profiles/<name>`` is in the default library; ``<library>/Nadare/<Game>`` and the b21
    ``<library>/Nadare/Nadare/<Game>`` are in ``<library>``. The one rule for "which library is
    this game folder in": callers must not compute ``parent.parent`` themselves (#1293).
    """
    folder = _real(game_dir)
    if folder.parent == default_root():
        return default_root()
    found = library_root_for(folder)
    return _real(found) if found is not None else None


def normalise_entries(config) -> bool:
    """Fold stored ``.../Nadare`` library entries into their library; ``True`` if changed.

    Only the config changes: an unplugged folder keeps its meaning because this is about the
    name, not the disk. Order is kept and the first of two equal entries wins.
    """
    stored = _stored(config)
    rewritten: list[Any] = []
    seen: set[str] = set()
    changed = False
    for entry in stored:
        if not isinstance(entry, Mapping):
            rewritten.append(entry)
            continue
        raw = entry.get("path")
        if not isinstance(raw, str) or "\x00" in raw:
            # Kept as it is: library_roots already ignores it, and a NUL would stop the whole
            # start-up upkeep (storage review round 2, A2).
            rewritten.append(entry)
            continue
        path = Path(os.path.normpath(os.path.expanduser(raw)))
        target = library_of(path)
        text = str(target)
        if target != path:
            changed = True
            entry = {**entry, "path": text}
        if text in seen:
            changed = True
            continue
        seen.add(text)
        rewritten.append(entry)
    if changed:
        config.data[CONFIG_KEY] = rewritten
    return changed


def library_role(config, path: str | os.PathLike[str]) -> str:
    """``"game_files"`` for a drive added only for game files, else ``"full"`` (#2517)."""
    root = _real(path)
    if root == default_root():
        return "full"
    for entry in _stored(config):
        if not isinstance(entry, Mapping):
            continue
        raw = entry.get("path")
        if isinstance(raw, str) and "\x00" not in raw and _real(raw) == root:
            return "game_files" if entry.get("role") == "game_files" else "full"
    return "full"


def add_library(
    config, path: str | os.PathLike[str], *, allow_game_files_only: bool = False
) -> Path:
    """Remember ``path`` as a library and return it resolved. The caller saves the config.

    A library may hold other files: games go in ``<path>/Nadare/<Game>``. The top of a drive is
    fine for the same reason. Refused: the filesystem root, home, a folder containing home, a
    personal folder, and a library that is already listed.

    With ``allow_game_files_only=True``, a writable drive that fails only prefix checks
    (e.g. NTFS/exFAT) is accepted and recorded with ``role="game_files"`` (#2517).
    """
    mapped = library_of(path)
    text = os.path.expanduser(str(mapped))
    if not str(path).strip() or not os.path.isabs(text):
        raise LibraryError(f"{path} is not a full folder path.")
    root = _real(text)
    reason = _unsafe_reason(root)
    if reason:
        raise LibraryError(
            f"{root} is {reason}. Pick a folder inside it, for example {root / 'Games'}."
        )
    out_of_reach = flatpakfs.unreachable_reason(root)
    if out_of_reach:
        raise LibraryError(out_of_reach)
    if root.exists() and not root.is_dir():
        raise LibraryError(f"{root} is a file, not a folder.")
    # Nadare/ itself can be a different mount from the selected root.
    role = "full"
    no_prefix = prefixguard.destination_problem(root / NADARE_DIR, library=True)
    if no_prefix:
        if allow_game_files_only and pairedstorage.is_game_files_only_drive(
            root / NADARE_DIR, library=True
        ):
            role = "game_files"
        else:
            raise LibraryError(no_prefix)
    if root in library_roots(config):
        raise LibraryError(f"{root} is already a library.")
    for other in library_roots(config):
        games = other if other == default_root() else other / NADARE_DIR
        if root == games or games in root.parents:
            raise LibraryError(
                f"{root} is inside the library {other}: its games are already there."
            )
    entry: dict[str, Any] = {"path": str(root)}
    if role == "game_files":
        entry["role"] = "game_files"
    config.data[CONFIG_KEY] = [*_stored(config), entry]
    return root


def remove_library(config, path: str | os.PathLike[str]) -> bool:
    """Forget the library ``path``; no file is touched. ``False`` when it was not listed."""
    root = _real(path)
    if root == default_root():
        raise LibraryError("The default library cannot be removed.")
    kept, removed = [], False
    for entry in _stored(config):
        raw = entry.get("path") if isinstance(entry, Mapping) else None
        if isinstance(raw, str) and _real(raw) == root:
            removed = True
            continue
        kept.append(entry)
    if removed:
        config.data[CONFIG_KEY] = kept
    return removed


# ---- manifest ---------------------------------------------------------------------------------


def install_id(config) -> str:
    """Create the local installation's ID only when saving a new game."""
    value = config.data.get("install_id")
    if not isinstance(value, str) or not value:
        value = config.data["install_id"] = uuid.uuid4().hex
    return value


def made_here(config, manifest: Manifest) -> tuple[str, ...]:
    """Only a matching maker can reclaim trees. Old manifests have no maker."""
    if manifest.install_id and manifest.install_id == config.data.get("install_id"):
        return manifest.made_by_nadare
    return ()


def write_manifest(
    profile: Mapping[str, Any], game_dir: str | os.PathLike[str], *, maker: str | None = None
) -> Path | None:
    """Write ``game_dir/nadare-game.json`` for ``profile``; ``None`` when it does not fit.

    Every folder the profile names must lie inside ``game_dir``; a game whose folders are
    elsewhere is not a library game and gets no manifest.
    """
    folder = _real(game_dir)
    data: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "backend": str(profile.get("backend") or ""),
        "title": str(profile.get("title") or ""),
    }
    owned = profile.get("owned_trees")
    owned = owned if isinstance(owned, list) else []
    made: list[str] = []
    for field, key in _FOLDERS.items():
        value = location._setting(profile, key)
        if value is None:
            continue
        target = _real(value)
        if not _inside(target, folder):
            # A prefix moved out of the game folder (a prefix-only Move) is not described: a
            # stale "prefix" here would send the game back to the old place (round 3, B-F5).
            continue
        data[field] = target.relative_to(folder).as_posix() or "."
        if key in owned:
            made.append(field)
    if not any(field in data for field in _FOLDERS):
        return None
    data["made_by_nadare"] = made
    if made and isinstance(maker, str) and maker:
        data["install_id"] = maker
    target = folder / MANIFEST_NAME
    folder.mkdir(parents=True, exist_ok=True)
    # A unique private temp name (a link planted in the game-writable folder is never
    # followed), fsync and a folder sync, so a crash leaves the old manifest or the new (#2322).
    atomicfile.write(target, json.dumps(data, indent=1) + "\n", mode=0o644, sync_dir=True)
    return target


def write_paired_manifest(
    profile: Mapping[str, Any],
    half: pairedstorage.Half,
    pair_id: str,
    *,
    maker: str | None = None,
) -> Path | None:
    """Write a schema-2 manifest inside one half's own wrapper folder (#2517).

    Never writes the other half's path: only a relative path inside ``half.folder`` and
    the game's ``pair_id``.
    """
    if half.folder is None or not pairedstorage.valid_pair_id(pair_id):
        return None
    # #2517 Neither startup nor a late Move callback may claim a substituted tree.
    if half.proof is not None and not pairedstorage.verify_half_proof(half):
        return None
    folder = _real(half.folder)
    target = _real(half.path)
    if not _inside(target, folder) or target == folder:
        return None
    field = half.role
    made = [field] if half.owned else []
    data: dict[str, Any] = {
        "schema": MANIFEST_PAIRED_SCHEMA,
        "backend": str(profile.get("backend") or ""),
        "title": str(profile.get("title") or ""),
        "role": field,
        "pair_id": pair_id,
        field: target.relative_to(folder).as_posix(),
        "made_by_nadare": made,
    }
    if made and isinstance(maker, str) and maker:
        data["install_id"] = maker
    out = folder / MANIFEST_NAME
    folder.mkdir(parents=True, exist_ok=True)
    atomicfile.write(out, json.dumps(data, indent=1) + "\n", mode=0o644, sync_dir=True)
    return out


def _game_folder(
    profile: Mapping[str, Any], name: str, default_root: str | os.PathLike[str] | None
) -> Path | None:
    """The folder Nadare made for this catalog game: :func:`location.game_folder` (#1372)."""
    return location.game_folder(profile, name, default_root)


def record_new_game(
    profile: Mapping[str, Any],
    name: str,
    *,
    default_root: str | os.PathLike[str] | None = None,
    maker: str | None = None,
) -> Path | None:
    """Write the manifest for a game Nadare just made a folder for; ``None`` when it has none.

    An imported game, a generic kind and a folder Nadare cannot write get nothing; never an
    error, the game works without it.
    """
    layout = pairedstorage.active_layout(profile)
    if layout is not None:
        first: Path | None = None
        for half in layout.halves():
            if not half.owned or half.folder is None:
                continue
            try:
                written = write_paired_manifest(profile, half, layout.pair_id, maker=maker)
            except OSError:
                continue
            if first is None and written is not None:
                first = written
        return first
    game_dir = _game_folder(profile, name, default_root)
    if game_dir is None:
        return None
    try:
        return write_manifest(profile, game_dir, maker=maker)
    except OSError:
        return None


def _matches(manifest: Manifest | None, profile: Mapping[str, Any]) -> bool:
    if manifest is None:
        return False
    game_dir = _real(manifest.game_dir)
    owned = profile.get("owned_trees")
    owned = owned if isinstance(owned, list) else []
    made: set[str] = set()
    for field, folder, key in (
        ("install", manifest.install_dir, "install_dir"),
        ("prefix", manifest.prefix, "prefix"),
    ):
        value = location._setting(profile, key)
        want = _real(value) if value is not None else None
        if want is not None and not _inside(want, game_dir):
            want = None  # a folder outside the game folder is never in its manifest
        if folder != want:
            return False
        if want is not None and key in owned:
            made.add(field)
    # What Nadare made follows the config's record, as write_manifest writes it: otherwise the
    # manifest keeps its first answer and a reader of it undoes the record (C2, 2026-11-21).
    if set(manifest.made_by_nadare) != made:
        return False
    # The title is part of the manifest: a rename must reach disk, or Find games would bring
    # the old name back (#W10-F3).
    return manifest.kind == profile.get("backend") and manifest.title == str(
        profile.get("title") or ""
    )


def sync_game(config, name: str, *, remember_library: bool = True) -> bool:
    """See :func:`_sync_game`; a damaged path (a NUL) skips the game (round 3, C-F4)."""
    try:
        return _sync_game(config, name, remember_library=remember_library)
    except ValueError as exc:
        log.warning("skipping %s: a stored folder is not a valid path: %s", name, exc)
        return False


def _sync_paired_game(
    config,
    name: str,
    profile: Mapping[str, Any],
    layout: pairedstorage.PairedLayout,
    *,
    remember_library: bool,
) -> bool:
    """Refresh schema-2 manifests and remember libraries for a paired game (#2517)."""
    if not _has_game_folders(profile):
        return False
    others = {n: p for n, p in config.profiles.items() if n != name}
    used_others = _used_folders(others)
    maker = config.data.get("install_id")
    changed = False
    for half in layout.halves():
        if not half.owned or half.folder is None:
            continue
        folder = half.folder
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            if any(u == folder or folder in u.parents for u in used_others):
                continue
        except OSError:
            continue
        manifest = read_manifest(folder)
        foreign = manifest and manifest.install_id and manifest.install_id != maker
        want_made = (half.role,) if half.owned else ()
        matches = (
            manifest is not None
            and manifest.role == half.role
            and manifest.pair_id == layout.pair_id
            and manifest.kind == profile.get("backend")
            and manifest.title == str(profile.get("title") or "")
            and tuple(manifest.made_by_nadare) == want_made
        )
        if not foreign and not matches:
            # Preserve the evidence used by the storage guard, even when a damaged
            # schema-2 manifest failed full validation during startup (#2517).
            identity = storage._read_manifest_pair_info(folder)
            if identity is not None:
                role, pair_id = identity
                if role not in (None, half.role) or pair_id not in (None, layout.pair_id):
                    continue
            try:
                write_paired_manifest(
                    profile,
                    half,
                    layout.pair_id,
                    maker=manifest.install_id if manifest else maker,
                )
            except OSError:
                pass
        if remember_library:
            library = library_root_for(folder)
            if library is not None:
                try:
                    add_library(
                        config,
                        library,
                        allow_game_files_only=(half.role == pairedstorage.ROLE_INSTALL),
                    )
                    changed = True
                except LibraryError:
                    pass
    return changed


def _sync_game(config, name: str, *, remember_library: bool = True) -> bool:
    """Bring an existing game's manifest and library up to date; ``True`` if the config changed.

    For a game Nadare laid out whose folder exists: (re)write its manifest when it is missing,
    damaged or stale (after a Move), and remember the library it is in (unless
    ``remember_library`` is false). Missing folders are never created. The caller saves the
    config when this returns ``True``.
    """
    profile = config.profiles.get(name)
    if not isinstance(profile, Mapping):
        return False
    layout = pairedstorage.active_layout(profile)
    if layout is not None:
        return _sync_paired_game(
            config, name, profile, layout, remember_library=remember_library
        )
    try:
        game_dir = _game_folder(profile, name, None)
        if game_dir is None or game_dir.is_symlink() or not game_dir.is_dir():
            return False
        others = {n: p for n, p in config.profiles.items() if n != name}
        if any(used == game_dir or game_dir in used.parents for used in _used_folders(others)):
            # Another game's folders are in there: its manifest is not this game's to replace
            # (storage review B3).
            return False
    except ValueError as exc:  # a NUL in a stored path must not stop Nadare starting (B5)
        log.warning("skipping %s: a stored folder is not a valid path: %s", name, exc)
        return False
    except OSError as exc:
        log.warning("skipping %s: cannot inspect its game folder %s: %s", name, game_dir, exc)
        return False
    if not _has_game_folders(profile):
        # Only a backend's own state is there (BackendContext.data_dir makes the folder on
        # any use): no manifest for a game that is not installed (#1362).
        return False
    manifest = read_manifest(game_dir)
    maker = config.data.get("install_id")
    foreign = manifest and manifest.install_id and manifest.install_id != maker
    if not foreign and not _matches(manifest, profile):
        try:
            # A legacy record does not prove which installation made these folders.
            write_manifest(profile, game_dir, maker=manifest.install_id if manifest else maker)
        except OSError:
            pass
    if not remember_library:
        return False
    library = library_root_for(game_dir)
    if library is None:
        return False
    try:
        add_library(config, library)
    except LibraryError:
        return False
    return True


def _set_up(config) -> bool:
    """Whether the ``libraries`` setting holds the user's choice: a list that is empty (every
    library removed) or has at least one usable entry. A damaged value is not (round 6)."""
    value = config.data.get(CONFIG_KEY)
    if not isinstance(value, list):
        return False
    return not value or any(
        isinstance(entry, Mapping) and isinstance(entry.get("path"), str) for entry in value
    )


def folder_moved(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a Move changed the game's own folder (``owned_dirs``), not only a prefix."""
    return before.get("owned_dirs") != after.get("owned_dirs")


def _has_game_folders(profile: Mapping[str, Any]) -> bool:
    """Whether the game's install folder or prefix exists (a manifest would describe them)."""
    for key in _FOLDERS.values():
        value = location._setting(profile, key)
        if value is not None:
            try:
                if Path(os.path.expanduser(value)).is_dir():
                    return True
            except OSError:
                continue
    return False


def record_profile_dir_ownership(profile: dict[str, Any], name: str) -> bool:
    """Record what Nadare made for a game kept in ``profiles/<name>/`` (#1362).

    b22..b24 installed some games into ``profiles/<name>/{prefix,install}`` without an
    ``owned_trees`` record, so Move only offered the prefix and Settings called the folder
    "an existing install". Only that exact layout, reached without any link, gets the record,
    and only when the profile has none: a record that leaves a tree out is the player's
    choice and stays. Uninstall offers the same folders before and after (Nadare's own
    ``profiles/<name>`` was already treated as its own). ``True`` when the profile changed.
    """
    if profile.get("owned_trees") is not None or not _catalog_kind(profile.get("backend")):
        return False
    home = paths.profiles_dir() / name
    wanted = {"prefix": home / "prefix", "install_dir": home / "install"}
    prefix = profile.get("prefix")
    if not isinstance(prefix, str) or not prefix.strip():
        return False
    owned: dict[str, str] = {}
    for key, expected in wanted.items():
        value = location._setting(profile, key)
        if value is None:
            continue
        path = Path(os.path.abspath(os.path.expanduser(value)))
        try:
            if path != Path(os.path.abspath(expected)) or path.resolve() != path:
                return False  # elsewhere, or reached through a link: not this layout
        except OSError:
            return False
        owned[key] = str(path)
    if "prefix" not in owned:
        return False
    profile["owned_trees"] = sorted(owned)
    profile["owned_paths"] = owned
    return True


def finish_interrupted(config) -> bool:
    """Finish or undo every Move and prefix rebuild a crash cut off; ``True`` if the config
    changed. The caller saves."""
    changed = False
    # Moves a crash interrupted (#1366 B-F2), before anything reads the games' paths.
    for note in relocate.finish_interrupted_moves(config.profiles):
        log.warning("interrupted move: %s", note)
        changed = True
    # A prefix rebuild a crash interrupted: its old prefix goes back (#1490).
    from . import prefixmove  # noqa: PLC0415 - keeps start-up imports light

    try:
        for note in prefixmove.finish_interrupted_rebuilds(config):
            log.warning("interrupted prefix rebuild: %s", note)
            changed = True
    except (OSError, ValueError):
        log.warning("could not settle an interrupted prefix rebuild", exc_info=True)
    # And an interrupted "Move into a library" of an import (#1372 phase 3).
    from . import importmove  # noqa: PLC0415 - importmove imports this module

    try:
        for note in importmove.finish_interrupted(config):
            log.warning("interrupted move into a library: %s", note)
            changed = True
    except (OSError, ValueError):
        log.warning("could not settle an interrupted move into a library", exc_info=True)
    # And an interrupted paired move across one or two drives (#2517).
    from . import pairedmove  # noqa: PLC0415 - pairedmove imports this module

    try:
        for note in pairedmove.finish_interrupted(config):
            log.warning("interrupted paired move: %s", note)
            changed = True
    except (OSError, ValueError):
        log.warning("could not settle an interrupted paired move", exc_info=True)
    return changed


def _cut_off(config) -> bool:
    """Whether a Move, a paired move, a prefix rebuild or a move into a library left a record."""
    from . import importmove, pairedmove, prefixmove  # noqa: PLC0415 - they import this module

    keys = (relocate.MOVE_IN_PROGRESS, pairedmove.JOURNAL_KEY, prefixmove.REBUILD_KEY)
    return importmove.unfinished_record(config) is not None or any(
        isinstance(profile, dict) and any(profile.get(key) is not None for key in keys)
        for profile in config.profiles.values()
    )


def settle_interrupted(config) -> None:
    """:func:`finish_interrupted` with its save, for a command that runs without the window.

    What another Nadare is still moving is left alone: each step skips a game whose operation
    lock is held."""
    from . import importmove  # noqa: PLC0415 - importmove imports this module

    if not _cut_off(config):
        return
    with config.locked():
        if finish_interrupted(config):
            config.save()
        importmove.forget_if_recorded(config)


def settle_before_command(config) -> None:
    """:func:`settle_interrupted` for a command line that then works on a game; never raises.

    Until it ran, the settings can name the folder the game was in before: a shortcut finds no
    game, and an install downloads a second copy there."""
    try:
        settle_interrupted(config)
    except Exception:  # noqa: BLE001 - the command itself reports what it cannot use
        log.warning("could not settle an interrupted move", exc_info=True)


def backfill(config) -> bool:
    """:func:`sync_game` for every game (games from before libraries existed); ``True`` if the
    config changed and should be saved.

    Libraries are remembered only while the setting does not exist yet (the first start with
    libraries; adding, picking or removing a library writes it). After that a library the user
    removed in Settings stays removed (round 4: it came back on every start); manifests are
    still written.
    """
    first = not _set_up(config)
    changed = normalise_entries(config)
    changed = finish_interrupted(config) or changed
    for name in list(config.profiles):
        profile = config.profiles.get(name)
        try:
            if isinstance(profile, dict):
                changed = record_profile_dir_ownership(profile, name) or changed
                changed = relocate.prune_pending_originals(profile) or changed
            changed = sync_game(config, name, remember_library=first) or changed
        except ValueError as exc:
            # One damaged profile (a NUL in a path) must not stop the others (round 2, B5).
            log.warning("skipping %s during library upkeep: %s", name, exc)
    return changed


def _catalog_kind(kind: object) -> bool:
    return isinstance(kind, str) and backends.one_per_game(kind)


def _unlinked(base: Path, relative: Path) -> bool:
    """Reject a link anywhere along a relative path before descending into it."""
    if relative.is_absolute() or ".." in relative.parts:
        return False
    for part in relative.parts:
        base = base / part
        if base.is_symlink():
            return False
    return True


def _read(game_dir: Path) -> Manifest:
    """The manifest in ``game_dir``; raises ``ValueError`` with a short reason."""
    file = game_dir / MANIFEST_NAME
    if file.is_symlink():
        raise ValueError("the manifest is a link")
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot read it ({exc.strerror or exc})") from None
    try:
        # A FIFO would block a plain read; only a regular file can hold the manifest.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("the manifest is not a regular file")
        raw = os.read(fd, MANIFEST_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read it ({exc.strerror or exc})") from None
    finally:
        os.close(fd)
    if len(raw) > MANIFEST_MAX_BYTES:
        raise ValueError("the manifest is too big")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("the manifest is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("the manifest is not a JSON object")
    schema = data.get("schema")
    if schema not in (MANIFEST_SCHEMA, MANIFEST_PAIRED_SCHEMA):
        raise ValueError(f"unknown manifest version {schema!r}")
    kind, title = data.get("backend"), data.get("title")
    if not _catalog_kind(kind):
        raise ValueError(f"{kind!r} is not a catalog game this Nadare knows")
    if not isinstance(title, str):
        raise ValueError("the title is not text")
    role: str | None = None
    pair_id: str | None = None
    if schema == MANIFEST_PAIRED_SCHEMA:
        role_val = data.get("role")
        pair_val = data.get("pair_id")
        if role_val not in _FOLDERS:
            raise ValueError(f"unknown paired role {role_val!r}")
        if not pairedstorage.valid_pair_id(pair_val):
            raise ValueError("pair_id is damaged")
        role = str(role_val)
        pair_id = str(pair_val)
        other_field = "prefix" if role == "install" else "install"
        if data.get(other_field) is not None:
            raise ValueError(f"paired {role} manifest must not name {other_field}")
    made = data.get("made_by_nadare", [])
    if not isinstance(made, list) or not all(isinstance(m, str) and m in _FOLDERS for m in made):
        raise ValueError("made_by_nadare is damaged")
    if role is not None and any(m != role for m in made):
        raise ValueError(f"paired {role} manifest can only claim {role}")
    found: dict[str, Path | None] = {}
    for field in _FOLDERS:
        value = data.get(field)
        if value is None:
            found[field] = None
            continue
        if not isinstance(value, str) or not value or os.path.isabs(value):
            raise ValueError(f"{field} must be a path inside the game folder")
        try:
            unlinked = _unlinked(game_dir, Path(value))
        except OSError as exc:
            # A damaged path (too long a name) is a damaged manifest, not a crash (#2454).
            raise ValueError(f"{field} cannot be checked ({exc.strerror or exc})") from None
        if not unlinked:
            raise ValueError(f"{field} must stay inside the game folder without links")
        target = _real(game_dir / value)
        if not _inside(target, game_dir):
            raise ValueError(f"{field} points outside the game folder")
        if target == _real(game_dir):
            # Uninstall would delete the whole folder, other games' too (storage review B2).
            raise ValueError(f"{field} must be a folder inside the game folder, not the folder")
        found[field] = target
    if role is not None and found[role] is None:
        raise ValueError(f"paired {role} manifest names no {role} folder")
    if found["install"] is None and found["prefix"] is None:
        raise ValueError("the manifest names no folder")
    # Nadare only ever makes ``install`` and ``prefix`` directly in the game folder. Anything
    # else a manifest names may be adopted, but never as Nadare's, so Uninstall cannot be
    # pointed at another game's folder by a planted manifest (storage review B2).
    real_dir = _real(game_dir)
    standard = {"install": real_dir / "install", "prefix": real_dir / "prefix"}
    return Manifest(
        game_dir=game_dir,
        kind=kind,
        install_id=data.get("install_id") if isinstance(data.get("install_id"), str) else None,
        title=title.strip() or kind,
        install_dir=found["install"],
        prefix=found["prefix"],
        made_by_nadare=tuple(
            m for m in made if found.get(m) is not None and found[m] == standard[m]
        ),
        role=role,
        pair_id=pair_id,
    )


def read_manifest(game_dir: str | os.PathLike[str]) -> Manifest | None:
    """The manifest in ``game_dir``, or ``None`` when there is none or it is unusable."""
    try:
        return _read(_real(game_dir))
    except ValueError:
        return None


# ---- scan and adopt ---------------------------------------------------------------------------


def _game_bases(root: Path) -> list[Path]:
    """Folders whose direct children are game folders, including the b21 layout."""
    if root == default_root():
        # profiles/Nadare holds games an old Move put there (V-3).
        return [root, root / NADARE_DIR]
    return [root / NADARE_DIR, root / NADARE_DIR / NADARE_DIR]


def _game_dirs(root: Path) -> list[Path]:
    found = []
    seen: set[Path] = set()
    for base in _game_bases(root):
        try:
            if not _unlinked(root, base.relative_to(root)):
                continue
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                manifest = entry / MANIFEST_NAME
                has_manifest = manifest.is_symlink() or manifest.exists()
            except OSError:
                continue
            if has_manifest and entry not in seen:
                seen.add(entry)
                found.append(entry)
    return found


def _used_folders(profiles: Mapping[str, Any]) -> set[Path]:
    """Every folder a game uses (:func:`location.claims`, #1372 step 2)."""
    found: set[Path] = set()
    for claim in location.claims(profiles):
        found.add(claim.folder)
        if claim.literal is not None:
            found.add(claim.literal)
    return found


def scan(config, root: str | os.PathLike[str]) -> tuple[list[Candidate], list[str]]:
    """Games in the library ``root`` that no profile uses yet, and notes on what was skipped.

    Reads ``<root>/Nadare/*/nadare-game.json`` (for the default library ``profiles/*/``), one
    level only. A damaged or untrusted manifest is skipped with a note, never an error.
    """
    if Path(os.path.expanduser(root)).is_symlink():
        return [], []
    real_root = _real(root)
    used = _used_folders(config.profiles)
    found: list[Candidate] = []
    notes: list[str] = []
    for game_dir in _game_dirs(real_root):
        game_dir = _real(game_dir)
        try:
            manifest = _read(game_dir)
        except ValueError as exc:
            notes.append(f"{game_dir}: skipped, {exc}")
            continue
        if manifest.kind in HELD_BACK_KINDS:
            continue
        folders = [p for p in (manifest.install_dir, manifest.prefix) if p is not None]
        if any(p in used for p in folders):
            continue  # already in the Library
        try:
            present = any(p.is_dir() for p in folders)
        except OSError as exc:
            notes.append(f"{game_dir}: skipped, cannot inspect its folders ({exc.strerror or exc})")
            continue
        if not present:
            notes.append(f"{game_dir}: skipped, only the manifest is left")
            continue
        other = backends.existing_profile(manifest.kind, config.profiles)
        if other is not None:
            notes.append(
                f"{game_dir}: skipped, {manifest.title} is already in your Library ({other})"
            )
            continue
        found.append(manifest)
    return found, notes


def reunite_pairs(candidates: Iterable[Candidate]) -> tuple[list[Candidate], list[str]]:
    """Pair schema-2 install and prefix halves that share ``(kind, pair_id)`` (#2517).

    Standard single-folder candidates pass through unchanged. Reunited pairs ALWAYS carry
    ``needs_confirmation=True`` so the player confirms before reuniting after a lost config.
    Missing halves and duplicate/ambiguous ``pair_id``s are reported in ``notes`` and never
    auto-paired or fabricated.
    """
    ready: list[Candidate] = []
    notes: list[str] = []
    groups: dict[tuple[str, str], dict[str, list[Candidate]]] = {}
    for item in candidates:
        if item.role is None:
            ready.append(item)
            continue
        if not item.pair_id or item.role not in _FOLDERS:
            notes.append(f"{item.game_dir}: skipped, damaged paired manifest")
            continue
        bucket = groups.setdefault((item.kind, item.pair_id), {"install": [], "prefix": []})
        bucket[item.role].append(item)

    for (kind, pair_id), bucket in groups.items():
        installs = bucket["install"]
        prefixes = bucket["prefix"]
        if len(installs) > 1 or len(prefixes) > 1:
            paths_text = ", ".join(str(c.game_dir) for c in installs + prefixes)
            notes.append(
                f"{paths_text}: skipped, duplicate pair_id ({pair_id[:8]}) is ambiguous — "
                "recover the right folders on purpose"
            )
            continue
        if installs and not prefixes:
            inst = installs[0]
            notes.append(
                f"{inst.game_dir}: skipped, {inst.title} is missing its Wine prefix half — "
                "reconnect the Linux drive or recover on purpose"
            )
            continue
        if prefixes and not installs:
            pref = prefixes[0]
            notes.append(
                f"{pref.game_dir}: skipped, {pref.title} is missing its game files half — "
                "reconnect the game drive or recover on purpose"
            )
            continue
        inst, pref = installs[0], prefixes[0]
        ready.append(
            Manifest(
                game_dir=inst.game_dir,
                kind=kind,
                title=inst.title or pref.title or kind,
                install_dir=inst.install_dir,
                prefix=pref.prefix,
                made_by_nadare=inst.made_by_nadare,
                version=inst.version,
                complete=inst.complete and pref.complete,
                install_id=inst.install_id,
                role=None,
                pair_id=pair_id,
                partner_dir=pref.game_dir,
                partner_install_id=pref.install_id,
                partner_made_by_nadare=pref.made_by_nadare,
                needs_confirmation=True,
            )
        )
    return ready, notes


# ---- games whose manifest is gone (step 4) ------------------------------------------------------


@dataclass(frozen=True)
class GameSpec:
    """What a catalog game looks like on disk (from the Add Game catalog)."""

    kind: str
    title: str
    exes: tuple[str, ...] = ()
    install_root: str = ""
    install_subdir: str = ""


def exe_at_path(folder: Path, name: str) -> Path | None:
    """``folder/name`` when ``name`` is a relative path (NTE's ``Client/.../HTGame.exe``) to a
    regular file that stays inside ``folder``; ``None`` for a bare name or anything else."""
    if "/" not in name and "\\" not in name:
        return None
    relative = name.replace("\\", "/")
    if relative.startswith("/") or ".." in relative.split("/"):
        return None
    target = folder / relative
    try:
        if not _unlinked(folder, Path(relative)) or not target.is_file():
            return None
        target.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return None
    return target


def _find_file(folder: Path, names: Iterable[str], depth: int) -> bool:
    """Whether one of ``names`` is a regular file in ``folder`` or up to ``depth`` levels below.

    A name that is a path is checked at exactly that place under ``folder``."""
    names = [n for n in names if n]
    if any(exe_at_path(folder, n) is not None for n in names):
        return True
    wanted = {n.lower() for n in names}
    stack = [(folder, 0)]
    while stack:
        current, level = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or (
                current.name == "drive_c" and entry.name.casefold() == "windows"
            ):
                continue
            if entry.name.lower() in wanted and entry.is_file():
                return True
            if level < depth and entry.is_dir():
                stack.append((entry, level + 1))
    return False


def match_game(game_dir: Path, spec: GameSpec) -> tuple[Path | None, Path | None] | None:
    """``(install_dir, prefix)`` when ``game_dir`` holds ``spec``'s program, else ``None``.

    Looks where Add Game lays a game out: ``install/`` (two levels deep) and, for a game the
    publisher's launcher installs, ``prefix/<install_root>/<install_subdir>/``.
    """
    if not spec.exes:
        return None
    install = game_dir / "install"
    prefix = game_dir / "prefix"
    has_prefix = _unlinked(game_dir, Path("prefix/drive_c")) and (prefix / "drive_c").is_dir()
    if not install.is_symlink() and install.is_dir() and _find_file(install, spec.exes, 2):
        return install, prefix if has_prefix else None
    if has_prefix and spec.install_root:
        inner = prefix / spec.install_root / spec.install_subdir
        if _unlinked(prefix, Path(spec.install_root) / spec.install_subdir) and _find_file(
            inner, spec.exes, 1
        ):
            return (install if not install.is_symlink() and install.is_dir() else None), prefix
    return None


def _guess(game_dir: Path, spec: GameSpec) -> Candidate | None:
    found = match_game(game_dir, spec)
    if found is None:
        return None
    install, prefix = found
    return Manifest(
        game_dir=game_dir,
        kind=spec.kind,
        title=spec.title or spec.kind,
        install_dir=_real(install) if install is not None else None,
        prefix=_real(prefix) if prefix is not None else None,
        made_by_nadare=(),  # a guess never claims Nadare made the files
    )


def find_unmarked(
    config, root: str | os.PathLike[str], specs: Iterable[GameSpec]
) -> list[Candidate]:
    """Best unmarked copy per catalog game. Only explicit searches do the deeper walk."""
    from . import librarywalk

    if Path(os.path.expanduser(root)).is_symlink():
        return []
    real_root = _real(root)
    if real_root == default_root():
        return []  # profiles/<name> holds every game's data; nothing to guess there
    return librarywalk.find(config, real_root, specs)


def reusable_folder(config, game_dir: str | os.PathLike[str], spec: GameSpec) -> Candidate | None:
    """``game_dir`` described for reuse by a new install of ``spec``, or ``None``.

    Reused when no profile uses it and it holds this game: a manifest for this kind (whose
    ``made_by_nadare`` is kept), or else the game's program (then nothing is owned).
    """
    if not _catalog_kind(spec.kind):
        return None
    folder = Path(os.path.expanduser(str(game_dir)))
    if folder.is_symlink() or not folder.is_dir():
        return None
    folder = _real(folder)
    used = _used_folders(config.profiles)
    if any(p == folder or folder in p.parents for p in used):
        return None
    manifest = read_manifest(folder)
    if manifest is not None:
        if manifest.kind != spec.kind:
            return None
        named = [p for p in (manifest.install_dir, manifest.prefix) if p is not None]
        if not any(p.is_dir() for p in named):
            return None  # only the manifest is left: a fresh install, not "files already there"
        return manifest
    if (folder / MANIFEST_NAME).exists():
        return None  # damaged or another game's: do not guess over it
    return _guess(folder, spec)


def _slugify(text: str) -> str:
    slug = "".join(c if c in _SLUG_CHARS else "-" for c in text.strip().lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug[:MAX_PROFILE_NAME].strip("-")


def _free_name(base: str, taken: Iterable[str]) -> str:
    taken = set(taken)
    if base not in taken:
        return base
    index = 2
    while True:
        suffix = f"-{index}"
        candidate = f"{base[: MAX_PROFILE_NAME - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        index += 1


def reclaim_matching_trees(config, name: str, profile: dict[str, Any]) -> None:
    """Recover a manual add's ownership only for the exact local manifest (#2526)."""
    if profile.get("owned_trees") is not None or not _catalog_kind(profile.get("backend")):
        return
    chosen = {}
    for field, key in _FOLDERS.items():
        value = profile.get(key)
        if value:
            path = Path(str(value)).expanduser()
            if not path.is_absolute() or path.name != field or path.is_symlink():
                return
            chosen[key] = path
    if not chosen:
        return
    folder = next(iter(chosen.values())).parent
    if folder.is_symlink():
        return
    manifest = read_manifest(folder)
    if not manifest or manifest.kind != profile.get("backend"):
        return
    for key in _FOLDERS.values():
        if getattr(manifest, key) != chosen.get(key):
            return
    made = made_here(config, manifest)
    if made:
        owned = [_FOLDERS[field] for field in made]
        profile["owned_trees"] = owned
        profile["owned_paths"] = {key: str(chosen[key]) for key in owned}
        if folder != default_root() / name:
            profile["owned_dirs"] = [str(folder)]


def _adopted_proof(folder: Path) -> dict[str, Any] | None:
    """Mark a folder this profile may delete, so another one put at its path later is not
    taken for it (#2594). None when it cannot be marked; the next sync tries again."""
    proof = folderproof.try_stamp(folder.resolve(), "pair")
    return proof.record() if proof is not None else None


def adopt(config, candidate: Candidate) -> str:
    """Add a profile for ``candidate`` and return its name. The caller saves the config."""
    base = _slugify(short_name(candidate.kind) or candidate.title) or "game"
    made = made_here(config, candidate)
    is_paired = bool(
        candidate.pair_id
        and pairedstorage.valid_pair_id(candidate.pair_id)
        and candidate.partner_dir is not None
        and candidate.install_dir is not None
        and candidate.prefix is not None
    )
    if is_paired:
        assert candidate.partner_dir is not None
        assert candidate.install_dir is not None
        assert candidate.prefix is not None
        assert candidate.pair_id is not None
        local_id = config.data.get("install_id")
        made_install = "install" in made
        made_prefix = bool(
            candidate.partner_install_id
            and candidate.partner_install_id == local_id
            and "prefix" in candidate.partner_made_by_nadare
        )
        folder_name = candidate.partner_dir.name
        taken = set(config.profiles)
        if not made_prefix and candidate.partner_dir.parent == default_root():
            taken.add(folder_name)
        name = _free_name(base, taken)
        if (
            made_prefix
            and candidate.partner_dir.parent == default_root()
            and folder_name not in config.profiles
            and valid_profile_name(folder_name)
        ):
            name = folder_name
        if not valid_profile_name(name):  # pragma: no cover
            raise LibraryError(f"cannot make a profile name for {candidate.title}")
        owned: list[str] = []
        owned_paths: dict[str, str] = {}
        if made_install:
            owned.append("install_dir")
            owned_paths["install_dir"] = str(candidate.install_dir.resolve())
        if made_prefix:
            owned.append("prefix")
            owned_paths["prefix"] = str(candidate.prefix.resolve())
        owned_dirs = pairedstorage.legacy_owned_dirs(
            candidate.game_dir, made_install, candidate.partner_dir, made_prefix
        )
        layout = pairedstorage.build_layout(
            pair_id=candidate.pair_id,
            install_path=candidate.install_dir,
            install_folder=candidate.game_dir if made_install else None,
            install_owned=made_install,
            prefix_path=candidate.prefix,
            prefix_folder=candidate.partner_dir if made_prefix else None,
            prefix_owned=made_prefix,
            install_proof=_adopted_proof(candidate.install_dir) if made_install else None,
            prefix_proof=_adopted_proof(candidate.prefix) if made_prefix else None,
        )
        values: dict[str, Any] = {
            "backend": candidate.kind,
            "title": candidate.title,
            "install_dir": str(candidate.install_dir),
            "prefix": str(candidate.prefix),
            pairedstorage.LAYOUT_KEY: layout,
        }
        if owned:
            values["owned_trees"] = owned
            values["owned_paths"] = owned_paths
        if owned_dirs:
            values["owned_dirs"] = owned_dirs
        config.add_profile(name, **values)
        location.refresh_record(config.profiles[name], name)
        return name
    folder_name = candidate.game_dir.name
    # Remove may delete profiles/<name> as profile data, independently of owned_trees.
    # An imported game must have a separate data folder.
    taken = set(config.profiles)
    if not made and candidate.game_dir.parent == default_root():
        taken.add(folder_name)
    name = _free_name(base, taken)
    if (
        made
        and candidate.game_dir.parent == default_root()
        and folder_name not in config.profiles
        and valid_profile_name(folder_name)
    ):
        # In the default library the game's folder is ``profiles/<profile name>``, and only that
        # folder of Nadare's own is deletable: keep the name it was made under (round 4).
        name = folder_name
    if not valid_profile_name(name):  # pragma: no cover - the slug rules make this unreachable
        raise LibraryError(f"cannot make a profile name for {candidate.title}")
    from . import steamstore

    steam = steamstore.profile_for(candidate.kind)
    if steam:
        config.add_profile(name, title=candidate.title, **steam)
        return name
    values: dict[str, Any] = {"backend": candidate.kind, "title": candidate.title}
    owned: list[str] = []
    for field, key in _FOLDERS.items():
        folder = getattr(candidate, "install_dir" if field == "install" else "prefix")
        if folder is None:
            continue
        values[key] = str(folder)
        if field in made:
            owned.append(key)
    if owned and candidate.game_dir != default_root() / name:
        # In the default library profiles/<name> is the game's folder by its name; an
        # owned_dirs entry there would be one the manifest repair does not accept (round 6).
        values["owned_dirs"] = [str(candidate.game_dir)]
    if owned:
        values["owned_trees"] = owned
        values["owned_paths"] = {key: str(Path(values[key]).resolve()) for key in owned}
    config.add_profile(name, **values)
    return name


__all__ = [
    "CONFIG_KEY",
    "Candidate",
    "LibraryError",
    "MANIFEST_MAX_BYTES",
    "MANIFEST_NAME",
    "MANIFEST_TMP_NAME",
    "MANIFEST_SCHEMA",
    "MANIFEST_PAIRED_SCHEMA",
    "GameSpec",
    "Manifest",
    "NADARE_DIR",
    "adopt",
    "backfill",
    "folder_moved",
    "add_library",
    "default_root",
    "display_path",
    "exe_at_path",
    "find_unmarked",
    "install_id",
    "library_roots",
    "library_role",
    "library_of_game_dir",
    "library_root_for",
    "made_here",
    "match_game",
    "normalise_entries",
    "read_manifest",
    "record_new_game",
    "record_profile_dir_ownership",
    "remove_library",
    "reunite_pairs",
    "reusable_folder",
    "scan",
    "sync_game",
    "write_manifest",
    "write_paired_manifest",
]
