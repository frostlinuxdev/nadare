# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Journaled Move for paired storage across one or two devices (#2517).

Supports both:
- splitting an existing game ("Keep game files here, move the Wine prefix to a Linux drive");
- moving one or both halves of an already-paired game across one or two drives.

Safety invariants:
- Unchanged trees are never copied or moved; their identity is still verified before commit.
- Every cross-restart identity check goes through :mod:`nadare.core.folderproof`.
- Originals of copied trees are NEVER deleted until both halves' identities, copied contents,
  and the durable config file on disk are verified.
- Interruption at any phase (``prepared``, ``moving``, ``staged``, ``committed``) recovers
  cleanly on the next start, or leaves all files and the journal intact until a missing drive
  returns.
"""

from __future__ import annotations

import copy
import hmac
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    backends,
    diskspace,
    flatpakfs,
    folderproof,
    fstype,
    gamefacts,
    libraries,
    location,
    pairedstorage,
    paths,
    prefixguard,
    process,
    relink,
    relocate,
    removal,
    storage,
)
from .events import Cancel
from .i18n import translate as tr

#: Profile key storing the active paired-move crash journal (#2517).
JOURNAL_KEY = "paired_move_in_progress"


@dataclass(frozen=True)
class MoveStep:
    """One tree that will actually move (either ``install`` or ``prefix``)."""

    role: pairedstorage.Role
    key: str  # "install_dir" or "prefix"
    source: Path
    destination: Path
    destination_folder: Path
    source_owned: bool
    destination_owned: bool


@dataclass(frozen=True)
class PairedMove:
    """Validated plan for moving one or both halves of a game (#2517)."""

    name: str
    pair_id: str
    steps: tuple[MoveStep, ...]
    unchanged_role: pairedstorage.Role | None
    install_path: Path
    install_folder: Path | None
    install_owned: bool
    prefix_path: Path
    prefix_folder: Path | None
    prefix_owned: bool
    identities: dict[Path, tuple[int, int]]
    storage_settings: dict[str, Any]
    prefix_is_default: bool = False


@dataclass
class MoveResult:
    committed: bool = False
    renamed_steps: list[str] = field(default_factory=list)
    copied_steps: list[str] = field(default_factory=list)
    removed_originals: list[Path] = field(default_factory=list)
    kept_originals: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return Path(os.path.abspath(a)) == Path(os.path.abspath(b))


def _overlaps(a: Path, b: Path) -> bool:
    try:
        ra, rb = a.resolve(), b.resolve()
    except OSError:
        ra, rb = Path(os.path.abspath(a)), Path(os.path.abspath(b))
    return ra == rb or ra in rb.parents or rb in ra.parents


def _existing_wrapper(
    profile: Mapping[str, Any], role: pairedstorage.Role, path: Path
) -> Path | None:
    layout = pairedstorage.active_layout(profile)
    if layout is not None:
        return layout.half(role).folder
    parent = path.parent
    if path.name in ("install", "prefix") and (
        parent.parent.name == location.NADARE_DIR or relink._is_profile_dir(parent)
    ):
        return parent.resolve()
    return None


def _check_install_library(library: Path, profiles: Mapping[str, Any], name: str) -> None:
    relink.check_library_target(library)
    reason = prefixguard.place_reason(library, allow_drive_top=True)
    if reason:
        raise relink.RelinkError(f"{library} is {reason}. Pick another folder.")
    out_of_reach = flatpakfs.unreachable_reason(library)
    if out_of_reach:
        raise relink.RelinkError(out_of_reach)
    write_err = fstype.write_problem(library / libraries.NADARE_DIR)
    if write_err:
        raise relink.RelinkError(write_err)
    who = relink._inside_other(profiles, name, library)
    if who:
        raise relink.RelinkError(f"That folder is inside {who}'s files. Pick another one.")


def _check_prefix_library(
    library: Path, profiles: Mapping[str, Any], name: str, *, is_default: bool
) -> None:
    if is_default:
        err = pairedstorage.check_prefix_library(library, is_default=True)
        if err:
            raise relink.RelinkError(err)
        return
    relink.check_library_target(library)
    relink.check_place(library, library=True)
    err = pairedstorage.check_prefix_library(library, is_default=False, needed_bytes=0)
    if err:
        raise relink.RelinkError(err)
    who = relink._inside_other(profiles, name, library)
    if who:
        raise relink.RelinkError(f"That folder is inside {who}'s files. Pick another one.")


def _storage_settings(profile: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: profile.get(key)
        for key in (
            "install_dir", "prefix", "wineprefix", "owned_trees", "owned_paths", "owned_dirs",
            pairedstorage.LAYOUT_KEY, JOURNAL_KEY,
        )
    }


def plan(
    config: Any,
    name: str,
    *,
    install_library: str | os.PathLike[str] | None = None,
    prefix_library: str | os.PathLike[str] | None = None,
    keep_install_in_place: bool = False,
    keep_prefix_in_place: bool = False,
    use_default_for_prefix: bool = False,
    defer_space_check: bool = False,
) -> PairedMove:
    """Validate and build a journaled paired move plan; touches nothing on disk (#2517)."""
    profile = config.profiles.get(name)
    if not isinstance(profile, dict):
        raise relink.RelinkError("The game is not in your library.")
    if profile.get(JOURNAL_KEY):
        raise relink.RelinkError(
            "An earlier move for this game did not finish. Restart Nadare first."
        )

    relink.check_move_storage(profile)
    install_raw = location._setting(profile, "install_dir")
    prefix_raw = location._setting(profile, "prefix") or location._setting(profile, "wineprefix")
    if not install_raw or not prefix_raw:
        raise relink.RelinkError(
            "This game needs both a game folder and a Wine prefix before it can be split or moved."
        )
    cur_install = relink._absolute(install_raw)
    cur_prefix = relink._absolute(prefix_raw)
    storage_problem = storage.check_profile_storage(
        profile, install_dir=cur_install, prefix=cur_prefix, profile_name=name
    )
    if storage_problem is not None:
        raise relink.RelinkError(storage_problem.message)

    if cur_install.is_symlink() or not cur_install.is_dir():
        raise relink.RelinkError(f"The game folder {cur_install} was not found or is a link.")
    if cur_prefix.is_symlink() or not cur_prefix.is_dir() or not relink._has_drive_c(cur_prefix):
        raise relink.RelinkError(
            f"{cur_prefix} does not look like a Wine prefix (no drive_c folder)."
        )
    if _overlaps(cur_install, cur_prefix):
        raise relink.RelinkError(
            "The game folder lies inside the Wine prefix, so they cannot be split here."
        )

    existing_layout = pairedstorage.active_layout(profile)
    pair_id = (
        existing_layout.pair_id if existing_layout is not None else pairedstorage.new_pair_id()
    )
    title = str(profile.get("title") or name)
    folder_name = libraries.game_folder_name(title)

    cur_install_owned = removal._created_by_nadare(profile, "install_dir", cur_install, name)
    cur_prefix_owned = removal._created_by_nadare(profile, "prefix", cur_prefix, name)
    cur_install_folder = _existing_wrapper(profile, pairedstorage.ROLE_INSTALL, cur_install)
    cur_prefix_folder = _existing_wrapper(profile, pairedstorage.ROLE_PREFIX, cur_prefix)

    steps: list[MoveStep] = []

    # Plan install half.
    if keep_install_in_place or install_library is None:
        final_install = cur_install.resolve()
        final_install_folder = cur_install_folder if cur_install_owned else None
        final_install_owned = cur_install_owned
    else:
        inst_lib = relink._absolute(install_library)
        _check_install_library(inst_lib, config.profiles, name)
        who = relink._other_inside(config.profiles, name, cur_install)
        if who:
            raise relink.RelinkError(
                f"{who} keeps files inside this game folder. Move or remove {who} first."
            )
        inst_home = relink.free_home(inst_lib, folder_name, config.profiles)
        dst_install = inst_home / "install"
        if _same_path(cur_install, dst_install):
            raise relink.RelinkError("The game folder is already there. Pick another library.")
        steps.append(
            MoveStep(
                role=pairedstorage.ROLE_INSTALL,
                key="install_dir",
                source=cur_install.resolve(),
                destination=dst_install,
                destination_folder=inst_home,
                source_owned=cur_install_owned,
                destination_owned=True,
            )
        )
        final_install = dst_install
        final_install_folder = inst_home
        final_install_owned = True

    # Plan prefix half.
    prefix_is_default = False
    if keep_prefix_in_place or (prefix_library is None and not use_default_for_prefix):
        final_prefix = cur_prefix.resolve()
        final_prefix_folder = cur_prefix_folder if cur_prefix_owned else None
        final_prefix_owned = cur_prefix_owned
    else:
        default_root = libraries.default_root()
        if use_default_for_prefix or (
            prefix_library is not None
            and _same_path(relink._absolute(prefix_library), default_root)
        ):
            prefix_is_default = True
            _check_prefix_library(default_root, config.profiles, name, is_default=True)
            pref_home = paths.profiles_dir().resolve() / name
            dst_prefix = pref_home / "prefix"
        else:
            assert prefix_library is not None
            pref_lib = relink._absolute(prefix_library)
            _check_prefix_library(pref_lib, config.profiles, name, is_default=False)
            pref_home = relink.free_home(pref_lib, folder_name, config.profiles)
            dst_prefix = pref_home / "prefix"
        who = relink._other_inside(config.profiles, name, cur_prefix)
        if who:
            raise relink.RelinkError(
                f"{who} also uses this prefix. Move or remove {who} first."
            )
        if _same_path(cur_prefix, dst_prefix):
            raise relink.RelinkError("The Wine prefix is already there. Pick another folder.")
        if dst_prefix.exists() or dst_prefix.is_symlink():
            raise relink.RelinkError(f"{dst_prefix} already exists. Pick another folder.")
        steps.append(
            MoveStep(
                role=pairedstorage.ROLE_PREFIX,
                key="prefix",
                source=cur_prefix.resolve(),
                destination=dst_prefix,
                destination_folder=pref_home,
                source_owned=cur_prefix_owned,
                destination_owned=True,
            )
        )
        final_prefix = dst_prefix
        final_prefix_folder = pref_home
        final_prefix_owned = True

    if not steps:
        raise relink.RelinkError("Nothing to move: pick a new location for at least one folder.")
    if _overlaps(final_install, final_prefix):
        raise relink.RelinkError("Game folder and Wine prefix destinations cannot overlap.")

    if any(_overlaps(step.destination, step.source) for step in steps):
        raise relink.RelinkError("Destination cannot overlap the source folder.")
    if not defer_space_check:
        _check_space(tuple(steps))

    moving_roles = {step.role for step in steps}
    unchanged_role: pairedstorage.Role | None = None
    if pairedstorage.ROLE_INSTALL not in moving_roles:
        unchanged_role = pairedstorage.ROLE_INSTALL
    elif pairedstorage.ROLE_PREFIX not in moving_roles:
        unchanged_role = pairedstorage.ROLE_PREFIX

    # #2517 Confirmation may outlive the drive or profile that was checked.
    anchors = {relocate._nearest_existing(s.destination_folder.parent) for s in steps}
    identities = {}
    for path in (cur_install, cur_prefix, *anchors):
        identity = folderproof.identity(path.resolve())
        if identity is None:
            raise relink.RelinkError(
                tr("A game folder or drive changed. Choose the location again.")
            )
        identities[path] = identity

    return PairedMove(
        identities=identities,
        storage_settings=copy.deepcopy(_storage_settings(profile)),
        name=name,
        pair_id=pair_id,
        steps=tuple(steps),
        unchanged_role=unchanged_role,
        install_path=final_install,
        install_folder=final_install_folder,
        install_owned=final_install_owned,
        prefix_path=final_prefix,
        prefix_folder=final_prefix_folder,
        prefix_owned=final_prefix_owned,
        prefix_is_default=prefix_is_default,
    )


def _check_space(steps: tuple[MoveStep, ...]) -> None:
    """The GUI defers this tree walk to the worker before the first write (#2517)."""
    # Check free space per destination device for any cross-device steps.
    per_device_need: dict[int, tuple[Path, int]] = {}
    for step in steps:
        try:
            same = relocate._same_device(step.source, step.destination)
        except OSError as exc:
            raise relink.RelinkError(f"Could not inspect {step.destination.parent}: {exc}") from exc
        if not same:
            need = diskspace.tree_bytes(step.source) + relocate.SPACE_MARGIN
            dev = diskspace._device(step.destination.parent)
            prev_path, prev_need = per_device_need.get(dev, (step.destination.parent, 0))
            per_device_need[dev] = (prev_path, prev_need + need)
    for target_parent, total_need in per_device_need.values():
        try:
            avail = diskspace.free_bytes(target_parent)
        except Exception as exc:  # noqa: BLE001
            raise relink.RelinkError(
                f"Could not read free space at {target_parent}: {exc}"
            ) from exc
        if avail < total_need:
            raise relink.RelinkError(
                f"Not enough space at {target_parent}: needs about "
                f"{diskspace.human_size(total_need)}, {diskspace.human_size(avail)} free."
            )

def _check_not_running(config: Any, name: str) -> None:
    """Refuse to move if the game or its launcher is running, or status cannot be probed (#2517)."""
    try:
        backend = backends.create(name, config)
    except Exception as exc:  # noqa: BLE001 - unknown means do not move
        raise relocate.RelocateError(
            f"Could not check whether the game is running ({exc})."
        ) from None
    try:
        st = backend.status()
    except Exception as exc:  # noqa: BLE001
        raise relocate.RelocateError(
            f"Could not check whether the game is running ({exc})."
        ) from None
    if gamefacts.is_running(st):
        raise relocate.RelocateError("The game is running. Close it first.")
    launcher_running = getattr(backend, "_launcher_running", None)
    if callable(launcher_running):
        try:
            if launcher_running():
                raise relocate.RelocateError("The game launcher is running. Close it first.")
        except relocate.RelocateError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise relocate.RelocateError(
                f"Could not check whether the game launcher is running ({exc})."
            ) from None


def _stamp_for_journal(path: Path, role: str) -> dict[str, Any]:
    proof = folderproof.try_stamp(path, role)
    if proof is None:
        raise relocate.RelocateError(
            f"Could not mark {path} before moving (is the drive writable?)."
        )
    return proof.record()


def begin_journal(config: Any, move: PairedMove) -> dict[str, Any]:
    """Stamp all halves, record the ``prepared`` journal in ``config`` and save durably."""
    profile = config.profiles.get(move.name)
    if not isinstance(profile, dict):
        raise relocate.RelocateError("The game was removed before the Move started.")

    saved = _disk_profile(config, move.name)
    if (
        saved is None
        or _storage_settings(saved) != move.storage_settings
        or _storage_settings(profile) != move.storage_settings
        or any(folderproof.identity(p) != identity for p, identity in move.identities.items())
    ):
        raise relocate.RelocateError(
            tr("A game folder or drive changed. Choose the location again.")
        )

    existing_layout = pairedstorage.active_layout(profile)
    step_entries: list[dict[str, Any]] = []
    for step in move.steps:
        src_proof = _stamp_for_journal(step.source, "move")
        src_pair_proof: dict[str, Any] | None = None
        if existing_layout is not None:
            existing_step_proof = existing_layout.half(step.role).proof
            if existing_step_proof is not None and folderproof.matches_remountable(
                step.source, "pair", existing_step_proof
            ):
                src_pair_proof = existing_step_proof
        step_entries.append(
            {
                "role": step.role,
                "key": step.key,
                "source": str(step.source),
                "destination": str(step.destination),
                "destination_folder": str(step.destination_folder),
                "source_owned": step.source_owned,
                "destination_owned": step.destination_owned,
                "source_proof": src_proof,
                "source_pair_proof": src_pair_proof,
                "partial_proof": None,
                "done": False,
                "method": None,
                "copy_proof": None,
            }
        )

    unchanged_entry: dict[str, Any] | None = None
    if move.unchanged_role is not None:
        unch_path = (
            move.install_path
            if move.unchanged_role == pairedstorage.ROLE_INSTALL
            else move.prefix_path
        )
        existing_proof = (
            existing_layout.half(move.unchanged_role).proof
            if existing_layout is not None
            else None
        )
        if existing_proof is not None and folderproof.matches_remountable(
            unch_path, "pair", existing_proof
        ):
            unch_proof = existing_proof
        else:
            unch_proof = _stamp_for_journal(unch_path, "pair")
        unchanged_entry = {
            "role": move.unchanged_role,
            "path": str(unch_path),
            "folder": (
                str(move.install_folder)
                if move.unchanged_role == pairedstorage.ROLE_INSTALL and move.install_folder
                else (
                    str(move.prefix_folder)
                    if move.unchanged_role == pairedstorage.ROLE_PREFIX and move.prefix_folder
                    else None
                )
            ),
            "owned": (
                move.install_owned
                if move.unchanged_role == pairedstorage.ROLE_INSTALL
                else move.prefix_owned
            ),
            "proof": unch_proof,
        }

    journal: dict[str, Any] = {
        "schema": pairedstorage.LAYOUT_SCHEMA,
        "phase": "prepared",
        "pair_id": move.pair_id,
        "steps": step_entries,
        "unchanged": unchanged_entry,
        "final": {
            "install_path": str(move.install_path),
            "install_folder": str(move.install_folder) if move.install_folder else None,
            "install_owned": move.install_owned,
            "prefix_path": str(move.prefix_path),
            "prefix_folder": str(move.prefix_folder) if move.prefix_folder else None,
            "prefix_owned": move.prefix_owned,
        },
    }
    with config.locked():
        profile[JOURNAL_KEY] = journal
        try:
            config.save()
        except BaseException:
            profile.pop(JOURNAL_KEY, None)
            raise
    return journal


def _matches_step_source(entry: Mapping[str, Any], path: Path) -> bool:
    """True when ``path`` is the recorded source folder (strict move proof, or remounted pair)."""
    source_proof = entry.get("source_proof")
    if folderproof.matches(path, "move", source_proof):
        return True
    # Only for already-paired directories whose st_dev shifted across an ntfs-3g/USB remount:
    # require BOTH remountable pair proof (same st_ino + pair token) AND constant-time match
    # of the move marker token so destructive roles are never weakened (#2517).
    pair_proof = entry.get("source_pair_proof")
    if pair_proof is None or not isinstance(source_proof, Mapping):
        return False
    move_token = source_proof.get("token")
    if not folderproof.valid_token(move_token):
        return False
    if not folderproof.matches_remountable(path, "pair", pair_proof):
        return False
    found_move = folderproof.read_token(path, "move")
    return found_move is not None and hmac.compare_digest(found_move, move_token)


def _verify_unchanged(journal: Mapping[str, Any]) -> bool:
    unch = journal.get("unchanged")
    if unch is None:
        return True
    if not isinstance(unch, Mapping):
        return False
    path_text = unch.get("path")
    proof = unch.get("proof")
    if not isinstance(path_text, str) or not path_text:
        return False
    target = Path(path_text)
    if target.is_symlink() or not target.is_dir():
        return False
    return folderproof.matches_remountable(target, "pair", proof)


def _verify_step_destination(entry: Mapping[str, Any]) -> bool:
    dst_text = entry.get("destination")
    if not isinstance(dst_text, str) or not dst_text:
        return False
    dst = Path(dst_text)
    if dst.is_symlink() or not dst.is_dir():
        return False
    method = entry.get("method")
    if method == "rename":
        return _matches_step_source(entry, dst)
    if method == "copy":
        if not folderproof.matches(dst, "move", entry.get("copy_proof")):
            return False
        src = Path(str(entry.get("source") or ""))
        if not src.is_dir() or not _matches_step_source(entry, src):
            return False
        return (
            relocate._same_files(relocate._stamps(src), relocate._stamps(dst))
            and relocate._links(src) == relocate._links(dst)
        )
    return False


def _discard_copy(path: Path, proof: Mapping[str, Any]) -> bool:
    """Recheck the opened copy so a path swap cannot redirect rollback (#2517)."""
    try:
        with removal.pinned_tree(path) as tree:
            # The final component must be a directory for O_NOFOLLOW, not the fd link.
            if not folderproof.matches(f"{tree.handle}/.", "move", proof):
                return False
            outcome = tree.delete(keep_move_marker=True)
            return not (outcome.mounts or outcome.leftovers or os.path.lexists(path))
    except OSError:
        return False


def _rollback_step_status(entry: Mapping[str, Any]) -> tuple[bool, bool]:
    """Undo one step safely using disk state + folderproof. Returns ``(clean, touched)`` (#2517).

    Handles both completed steps (``done=True``) and crash-window steps where ``move_tree``
    already created ``.nadare-partial``, renamed ``source`` -> ``destination``, or renamed
    ``.nadare-partial`` -> ``destination`` before the journal's ``done`` save reached disk.
    """
    src_text = entry.get("source")
    dst_text = entry.get("destination")
    if (
        not isinstance(src_text, str)
        or not src_text
        or not isinstance(dst_text, str)
        or not dst_text
    ):
        return False, False
    src = Path(src_text)
    dst = Path(dst_text)
    partial = dst.with_name(dst.name + relocate.PARTIAL_SUFFIX)
    touched = False

    # #2517 Don't discard a partial or its journal while either drive is unavailable.
    partial_proof = entry.get("partial_proof")
    if os.path.lexists(partial):
        if not (
            folderproof.matches(partial, "move", partial_proof)
            and folderproof.matches(src, "move", entry.get("source_proof"))
        ):
            return False, False
        if not _discard_copy(partial, partial_proof):
            return False, True
        touched = True
    elif partial_proof and not dst.parent.parent.is_dir():
        return False, False

    method = entry.get("method")
    src_exists = os.path.lexists(src)
    dst_exists = os.path.lexists(dst)

    # 2. Same-device rename (recorded or crashed right after os.rename(src, dst) before save).
    if method == "rename" or (method is None and not src_exists and dst_exists):
        if not dst_exists:
            ok = os.path.isdir(src) and _matches_step_source(entry, src)
            return ok, touched
        if src_exists:
            return False, touched
        if not _matches_step_source(entry, dst):
            return False, touched
        try:
            os.rename(dst, src)
        except OSError:
            return False, touched
        touched = True
    # 3. Cross-device copy (recorded or crashed right after os.rename(partial, dst) before save).
    elif method == "copy" or (method is None and src_exists and dst_exists):
        if dst_exists:
            copy_proof = entry.get("copy_proof") or entry.get("partial_proof")
            if not (
                src.is_dir()
                and _matches_step_source(entry, src)
                and copy_proof is not None
                and folderproof.matches(dst, "move", copy_proof)
            ):
                return False, touched
            if not _discard_copy(dst, copy_proof):
                return False, True
            touched = True
        else:
            if not (os.path.isdir(src) and _matches_step_source(entry, src)):
                return False, touched
    else:
        # Neither moved nor copied yet: confirm source is still intact before clearing journal.
        if not (os.path.isdir(src) and _matches_step_source(entry, src)):
            return False, touched

    folder_text = entry.get("destination_folder")
    if isinstance(folder_text, str) and folder_text:
        _rmdir_if_empty(Path(folder_text))
    return True, touched


def _rollback_step(entry: Mapping[str, Any]) -> bool:
    """Undo one step safely using its folderproof identity. True if completely clean."""
    clean, _touched = _rollback_step_status(entry)
    return clean


def _rmdir_if_empty(folder: Path) -> None:
    try:
        folder.rmdir()
    except OSError:
        pass


def _disk_profile(config: Any, name: str) -> dict[str, Any] | None:
    try:
        raw = json.loads(Path(config.path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    profiles = raw.get("profiles") if isinstance(raw, dict) else None
    profile = profiles.get(name) if isinstance(profiles, dict) else None
    return profile if isinstance(profile, dict) else None


def remove_pending_original(
    config: Any, name: str, old: Path, new: Path
) -> relocate.OriginalRemoval:
    """A queued cleanup can outlive the drive or another window's Move (#2517)."""
    try:
        with process.OperationLock(name):
            saved = _disk_profile(config, name)
            if saved is not None:
                return relocate.remove_paired_original(saved, old, new)
    except process.ProfileLockError:
        pass
    return relocate.OriginalRemoval(False)


def _saved_config_matches(config: Any, name: str, install_path: Path, prefix_path: Path) -> bool:
    """Verify the saved config file on disk already points at both committed halves (#2517)."""
    profile = _disk_profile(config, name)
    if profile is None or JOURNAL_KEY in profile:
        return False
    saved_install = profile.get("install_dir")
    saved_prefix = profile.get("prefix")
    if not isinstance(saved_install, str) or not isinstance(saved_prefix, str):
        return False
    return _same_path(Path(saved_install), install_path) and _same_path(
        Path(saved_prefix), prefix_path
    )


def _apply_commit_changes(
    profile: dict[str, Any],
    name: str,
    journal: Mapping[str, Any],
) -> list[tuple[Path, Path]]:
    """Apply committed paired move updates to ``profile`` in memory; return pending originals."""
    steps = journal["steps"]
    final = journal["final"]
    roots = [(Path(s["source"]), Path(s["destination"])) for s in steps]
    changes = relink.path_changes(profile, roots)

    install_path = Path(final["install_path"]).resolve()
    prefix_path = Path(final["prefix_path"]).resolve()
    install_folder = (
        Path(final["install_folder"]).resolve() if final.get("install_folder") else None
    )
    prefix_folder = Path(final["prefix_folder"]).resolve() if final.get("prefix_folder") else None
    install_owned = bool(final.get("install_owned"))
    prefix_owned = bool(final.get("prefix_owned"))
    pair_id = str(journal["pair_id"])

    changes["install_dir"] = str(install_path)
    changes["prefix"] = str(prefix_path)
    if "wineprefix" in profile:
        changes["wineprefix"] = str(prefix_path)

    installed = profile.get("installed_prefix")
    for s in steps:
        if (
            s["role"] == pairedstorage.ROLE_PREFIX
            and installed
            and _same_path(Path(str(installed)), Path(s["source"]))
        ):
            changes["installed_prefix"] = str(prefix_path)

    owned_trees: list[str] = []
    owned_paths: dict[str, str] = {}
    if install_owned:
        owned_trees.append("install_dir")
        owned_paths["install_dir"] = str(install_path)
    if prefix_owned:
        owned_trees.append("prefix")
        owned_paths["prefix"] = str(prefix_path)
    owned_dirs = pairedstorage.legacy_owned_dirs(
        install_folder, install_owned, prefix_folder, prefix_owned
    )

    if owned_trees:
        changes["owned_trees"] = owned_trees
        changes["owned_paths"] = owned_paths
    else:
        profile.pop("owned_trees", None)
        profile.pop("owned_paths", None)
    if owned_dirs:
        changes["owned_dirs"] = owned_dirs
    else:
        profile.pop("owned_dirs", None)

    # Never overwrite the marker of a half that did not move (or a renamed half whose existing
    # pair proof is already valid) before config.save() commits (#2517 B-2).
    unch = journal.get("unchanged")
    unch_role = unch.get("role") if isinstance(unch, Mapping) else None
    unch_proof = unch.get("proof") if isinstance(unch, Mapping) else None
    steps_by_role = {
        s.get("role"): s for s in steps if isinstance(s, Mapping) and s.get("role")
    }

    def _proof_for(role: pairedstorage.Role, path: Path) -> dict[str, Any] | None:
        if unch_role == role and isinstance(unch_proof, Mapping):
            return dict(unch_proof)
        step_entry = steps_by_role.get(role)
        if step_entry is not None and step_entry.get("method") == "rename":
            src_pair = step_entry.get("source_pair_proof")
            if isinstance(src_pair, Mapping) and folderproof.matches_remountable(
                path, "pair", src_pair
            ):
                return dict(src_pair)
        return pairedstorage.stamp_half(path)

    install_proof = _proof_for(pairedstorage.ROLE_INSTALL, install_path)
    prefix_proof = _proof_for(pairedstorage.ROLE_PREFIX, prefix_path)
    if install_proof is None or prefix_proof is None:
        raise relocate.RelocateError(tr("Could not verify the moved folder."))
    changes[pairedstorage.LAYOUT_KEY] = pairedstorage.build_layout(
        pair_id=pair_id,
        install_path=install_path,
        install_folder=install_folder,
        install_owned=install_owned,
        prefix_path=prefix_path,
        prefix_folder=prefix_folder,
        prefix_owned=prefix_owned,
        install_proof=install_proof,
        prefix_proof=prefix_proof,
    )

    pending_to_clean: list[tuple[Path, Path]] = []
    merged = {**profile, **changes}
    for s in steps:
        if s.get("method") == "copy" and s.get("source_owned"):
            old_p = Path(s["source"])
            new_p = Path(s["destination"])
            # #2517 The original may have changed while stamping the other half.
            if not folderproof.matches(old_p, "move", s["source_proof"]):
                continue
            pending = relocate.with_pending_original(
                changes, merged, old_p, new_p, copy_proof=s["copy_proof"]
            )
            # #2517 Do not queue a new occupant stamped during a drive swap.
            if not folderproof.matches(old_p, "move", s["source_proof"]):
                continue
            changes = pending
            merged.update(changes)
            pending_to_clean.append((old_p, new_p))

    profile.update(changes)
    profile.pop(JOURNAL_KEY, None)
    location.refresh_record(profile, name)
    return pending_to_clean


def _remember_libraries(
    config: Any, install_folder: Path | None, prefix_folder: Path | None
) -> None:
    """Register any destination libraries on ``config`` (caller saves atomically with commit)."""
    for half_folder, is_install in (
        (install_folder, True),
        (prefix_folder, False),
    ):
        if half_folder is None:
            continue
        lib = libraries.library_root_for(half_folder)
        if lib is not None:
            try:
                libraries.add_library(config, lib, allow_game_files_only=is_install)
            except libraries.LibraryError:
                pass


def _commit(config: Any, name: str, profile: dict[str, Any], journal: Mapping[str, Any]) -> None:
    """Commit both locations together, including when finishing a move after restart (#2517)."""
    final = journal["final"]
    with config.locked():
        backup = copy.deepcopy(profile)
        libraries_before = copy.deepcopy(config.data.get(libraries.CONFIG_KEY))
        saving = False
        try:
            _apply_commit_changes(profile, name, journal)
            _remember_libraries(
                config,
                Path(final["install_folder"]) if final.get("install_folder") else None,
                Path(final["prefix_folder"]) if final.get("prefix_folder") else None,
            )
            saving = True
            config.save()
            if not _saved_config_matches(
                config, name, Path(final["install_path"]), Path(final["prefix_path"])
            ):
                raise relocate.RelocateError(
                    "Saved config did not reflect the new locations; originals were kept."
                )
        except BaseException:
            # A save can fail after os.replace. Only undo a staged move when the old
            # journal is still durable. On an unreadable disk preserve both trees (#2517).
            if not saving or (_disk_profile(config, name) or {}).get(JOURNAL_KEY) == journal:
                profile.clear()
                profile.update(backup)
                if libraries_before is None:
                    config.data.pop(libraries.CONFIG_KEY, None)
                else:
                    config.data[libraries.CONFIG_KEY] = libraries_before
            raise


def _rollback_all(config: Any, profile: dict[str, Any], journal: Mapping[str, Any]) -> bool:
    """Roll back every step in ``journal`` in reverse order; clear journal only if 100% clean."""
    steps = journal.get("steps")
    if not isinstance(steps, list):
        return False
    # #2517 A partly deleted staged copy must resume rollback, never commit on retry.
    if journal.get("phase") == "staged" and any(s.get("method") == "copy" for s in steps):
        with config.locked():
            profile[JOURNAL_KEY] = {**journal, "phase": "rolling_back"}
            try:
                config.save()
            except OSError:
                return False
    clean = True
    for entry in reversed(steps):
        if isinstance(entry, Mapping):
            clean = _rollback_step(entry) and clean
        else:
            clean = False
    if clean:
        with config.locked():
            saved_journal = profile.pop(JOURNAL_KEY, None)
            try:
                config.save()
            except OSError:
                if saved_journal is not None:
                    profile[JOURNAL_KEY] = saved_journal
                clean = False
    return clean


def _save_journal(config: Any, name: str, journal: dict[str, Any]) -> None:
    """Bind ``journal`` onto the live profile before saving (``Config.save`` replaces dicts)."""
    with config.locked():
        config.profiles[name][JOURNAL_KEY] = journal
        config.save()


def execute(
    config: Any,
    move: PairedMove,
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> MoveResult:
    """Run a planned paired move with OperationLock, crash journal, rollback, durable commit."""
    lock = process.OperationLock(move.name)
    try:
        lock.acquire()
    except process.ProfileLockError as exc:
        if exc.unusable:
            raise relocate.RelocateError(str(exc)) from None
        raise relocate.RelocateError(process.OPERATION_BUSY.format(name=move.name)) from None

    try:
        _check_not_running(config, move.name)
        _check_space(move.steps)
        result = MoveResult()
        journal = begin_journal(config, move)
        profile = config.profiles[move.name]

        try:
            journal["phase"] = "moving"
            _save_journal(config, move.name, journal)

            for step, entry in zip(move.steps, journal["steps"], strict=True):
                if not _verify_unchanged(journal):
                    raise relocate.RelocateError(
                        "The unchanged half of this game disappeared or changed; move cancelled."
                    )
                if not _matches_step_source(entry, step.source):
                    raise relocate.RelocateError(
                        f"Source folder {step.source} changed before moving; nothing was moved."
                    )
                relink.clear_stale_folder(step.destination_folder, config.profiles)

                def _checkpoint_partial(partial: Path, _entry: dict[str, Any] = entry) -> None:
                    token = _entry["source_proof"]["token"]
                    p_proof = folderproof.try_stamp(partial, "move", token=token)
                    if p_proof is None:
                        raise relocate.RelocateError(
                            f"Could not mark unfinished copy {partial} before copying."
                        )
                    _entry["partial_proof"] = p_proof.record()
                    _save_journal(config, move.name, journal)

                moved = relocate.move_tree(
                    step.source,
                    step.destination,
                    cancel=cancel,
                    progress=progress,
                    on_partial=_checkpoint_partial,
                )
                if moved.renamed:
                    entry["method"] = "rename"
                    result.renamed_steps.append(step.role)
                else:
                    # #2517 The partial was renamed intact. Stamping again could bless a swap.
                    copy_proof = entry["partial_proof"]
                    if not folderproof.matches(step.destination, "move", copy_proof):
                        raise relocate.RelocateError(tr("Could not verify the moved folder."))
                    entry["method"] = "copy"
                    entry["copy_proof"] = copy_proof
                    result.copied_steps.append(step.role)
                entry["done"] = True
                _save_journal(config, move.name, journal)

            journal["phase"] = "staged"
            _save_journal(config, move.name, journal)

            # Phase 3: verify both halves' identities and contents BEFORE committing config.
            if not _verify_unchanged(journal) or not all(
                _verify_step_destination(entry) for entry in journal["steps"]
            ):
                raise relocate.RelocateError(
                    "Verification failed after staging the move; originals were kept."
                )

            _commit(config, move.name, profile, journal)
        except BaseException:
            # #2517 Never undo a rename after the new config may have replaced the old one.
            if JOURNAL_KEY in profile:
                _rollback_all(config, profile, journal)
            raise

        result.committed = True

        # Write schema-2 manifests (best effort; libraries were already persisted in commit).
        maker = libraries.install_id(config)
        libraries.record_new_game(profile, move.name, maker=maker)

        # Phase 4: clean up owned originals of copied steps ONLY after durable commit.
        for step, entry in zip(move.steps, journal["steps"], strict=True):
            if entry.get("method") != "copy":
                continue
            if (
                not step.source_owned
                or not folderproof.matches(step.source, "move", entry["source_proof"])
                or not folderproof.matches(step.destination, "move", entry["copy_proof"])
            ):
                result.kept_originals.append(step.source)
                continue
            outcome = relocate.remove_paired_original(profile, step.source, step.destination)
            with config.locked():
                relocate.forget_pending_original(profile, step.source)
                try:
                    config.save()
                except OSError:
                    pass
            if outcome.removed:
                result.removed_originals.append(step.source)
                _tidy_empty_old_wrapper(step.source.parent)
            else:
                result.kept_originals.append(step.source)
                if outcome.reason:
                    result.warnings.append(outcome.reason)

        return result
    finally:
        lock.release()


def _tidy_empty_old_wrapper(folder: Path) -> None:
    """Remove an old Nadare/<Game> wrapper ONLY if it holds nothing left (drops lone manifest)."""
    if folder.is_symlink() or not folder.is_dir():
        return
    if folder.parent.name != location.NADARE_DIR:
        return
    removal._drop_lone_manifest(folder)
    _rmdir_if_empty(folder)


def _journal_paths_match(journal: Mapping[str, Any], profile: Mapping[str, Any]) -> bool:
    """Only commit paths verified by the journal, even if the config was damaged (#2517)."""
    final = journal["final"]
    if not pairedstorage.valid_pair_id(journal.get("pair_id")):
        return False
    halves = list(journal["steps"])
    if journal.get("unchanged") is not None:
        halves.append(journal["unchanged"])
    if len(halves) != 2 or not all(isinstance(h, Mapping) for h in halves):
        return False
    roles = [h.get("role") for h in halves]
    for role in (pairedstorage.ROLE_INSTALL, pairedstorage.ROLE_PREFIX):
        if role not in roles:
            return False
        half = halves[roles.index(role)]
        moved = half is not journal.get("unchanged")
        path = half.get("destination" if moved else "path")
        folder = half.get("destination_folder" if moved else "folder")
        owned = half.get("destination_owned" if moved else "owned")
        source = half.get("source") if moved else path
        configured = (
            location._setting(profile, "install_dir")
            if role == pairedstorage.ROLE_INSTALL
            else location._setting(profile, "prefix") or location._setting(profile, "wineprefix")
        )
        if (
            not isinstance(path, str)
            or "\x00" in path
            or not Path(path).is_absolute()
            or path != final.get(f"{role}_path")
            or folder != final.get(f"{role}_folder")
            or (folder is not None and folder != str(Path(path).parent))
            or not isinstance(owned, bool)
            or owned is not final.get(f"{role}_owned")
            or not isinstance(source, str)
            or not configured
            or source != str(relink._absolute(configured).resolve())
        ):
            return False
    return True


def _already_undone(entry: Mapping[str, Any]) -> bool:
    """A proven source and absent destination can reveal an interrupted rollback (#2517)."""
    src, dst = Path(entry["source"]), Path(entry["destination"])
    return (
        not os.path.lexists(dst)
        and not os.path.lexists(dst.with_name(dst.name + relocate.PARTIAL_SUFFIX))
        and _matches_step_source(entry, src)
        and (entry.get("method") != "copy" or not storage._drive_looks_gone(dst))
    )


def finish_interrupted(config: Any) -> list[str]:
    """Recover paired moves interrupted at any phase; locks per profile and saves config (#2517)."""
    notes: list[str] = []
    for name, profile in list(config.profiles.items()):
        if not isinstance(profile, dict):
            continue
        if JOURNAL_KEY not in profile:
            continue
        lock = process.OperationLock(name)
        try:
            lock.acquire()
        except process.ProfileLockError:
            continue  # another operation or window owns this profile right now
        try:
            journal = profile.get(JOURNAL_KEY)
            # #2517 Another window can finish between Config.load and lock acquisition.
            saved = _disk_profile(config, name)
            if journal is None or saved is None or saved.get(JOURNAL_KEY) != journal:
                continue
            if not isinstance(journal, Mapping):
                backup = copy.deepcopy(profile)
                with config.locked():
                    profile.pop(JOURNAL_KEY, None)
                    try:
                        config.save()
                    except OSError:
                        profile.clear()
                        profile.update(backup)
                        continue
                notes.append(f"{name}: removed unreadable paired-move journal")
                continue
            phase = journal.get("phase")
            steps = journal.get("steps")
            final = journal.get("final")
            if (
                phase not in ("prepared", "moving", "staged", "rolling_back")
                or not isinstance(steps, list)
                or not steps
                or not isinstance(final, Mapping)
                or not _journal_paths_match(journal, profile)
            ):
                notes.append(f"{name}: paired-move journal is damaged; kept without moving files")
                continue

            all_done = all(isinstance(s, Mapping) and s.get("done") is True for s in steps)

            if phase != "rolling_back" and (phase == "staged" or all_done):
                if _verify_unchanged(journal) and all(
                    _verify_step_destination(s) for s in steps
                ):
                    try:
                        _commit(config, name, profile, journal)
                    except (OSError, relocate.RelocateError):
                        notes.append(f"{name}: could not confirm saved paired move; files kept.")
                        continue
                    maker = libraries.install_id(config)
                    libraries.record_new_game(profile, name, maker=maker)
                    notes.append(f"{name}: finished interrupted paired move")
                    continue
                # A crash may have undone only the last of two steps. Resume below
                # only with evidence of rollback, never just a missing drive (#2517).
                if not any(_already_undone(entry) for entry in steps):
                    notes.append(
                        f"{name}: interrupted paired move is unresolved (a drive may be missing); "
                        "files and recovery record kept."
                    )
                    continue

            if not _verify_unchanged(journal):
                notes.append(
                    f"{name}: interrupted paired move cannot verify unchanged folder; "
                    "files and recovery record kept."
                )
                continue

            rolled_any = False
            rollback_ok = True
            for entry in reversed(steps):
                if not isinstance(entry, Mapping):
                    rollback_ok = False
                    continue
                ok, touched = _rollback_step_status(entry)
                if touched:
                    rolled_any = True
                if not ok:
                    rollback_ok = False

            if not rollback_ok:
                notes.append(
                    f"{name}: could not finish rolling back interrupted paired move; "
                    "files and recovery record kept."
                )
                continue

            backup = copy.deepcopy(profile)
            with config.locked():
                profile.pop(JOURNAL_KEY, None)
                try:
                    config.save()
                except OSError:
                    profile.clear()
                    profile.update(backup)
                    notes.append(
                        f"{name}: could not save paired-move rollback; recovery record kept."
                    )
                    continue
            if rolled_any:
                notes.append(f"{name}: put back folders from an interrupted paired move")
            else:
                notes.append(f"{name}: cleared an interrupted paired move that had not moved files")
        finally:
            lock.release()
    return notes


__all__ = [
    "JOURNAL_KEY",
    "MoveResult",
    "MoveStep",
    "PairedMove",
    "begin_journal",
    "execute",
    "finish_interrupted",
    "plan",
    "remove_pending_original",
]
