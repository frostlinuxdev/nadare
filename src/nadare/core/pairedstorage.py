# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Paired storage layout: game files on one drive, Wine prefix on a Linux drive (#2517).

Each paired game gets a trusted pair identifier (``pair_id``) and a versioned
``storage_layout`` record with two explicit roles (``install`` and ``prefix``).
Ownership evidence is kept per half: legacy and imported folders stay unowned
unless proven by both the layout record and the profile's ``owned_trees`` /
``owned_paths`` provenance.

Older Nadare builds do not read ``storage_layout``: paired profiles store both
owned wrapper folders in ``owned_dirs`` (when owned), so older builds see two
entries, refuse single-folder inference (``location._legacy_game_folder`` returns
``None``), refuse single-folder Move/ImportMove, and skip schema-2 manifests.
"""

from __future__ import annotations

import copy
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import directkinds, folderproof
from .paths import real as _real

#: Profile key holding the versioned paired storage layout (#2517).
LAYOUT_KEY = "storage_layout"
#: Schema version of ``storage_layout``; unknown versions are rejected.
LAYOUT_SCHEMA = 2
#: Mode marker inside ``storage_layout``.
MODE_PAIRED = "paired"

Role = Literal["install", "prefix"]
ROLE_INSTALL: Role = "install"
ROLE_PREFIX: Role = "prefix"
ROLES: tuple[Role, Role] = (ROLE_INSTALL, ROLE_PREFIX)

#: Map layout role -> profile path key.
ROLE_TO_KEY: dict[Role, Literal["install_dir", "prefix"]] = {
    ROLE_INSTALL: "install_dir",
    ROLE_PREFIX: "prefix",
}
KEY_TO_ROLE: dict[str, Role] = {"install_dir": ROLE_INSTALL, "prefix": ROLE_PREFIX}

#: Minimum free space required on a Linux prefix drive before offering or planning a split (#2517).
PREFIX_MIN_FREE_BYTES = 1 * 1024**3

_PAIR_ID_BYTES = 16
_HEX_CHARS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class Half:
    """One recorded half of a paired game (``install`` or ``prefix``)."""

    role: Role
    key: Literal["install_dir", "prefix"]
    path: Path
    folder: Path | None
    owned: bool
    proof: dict[str, Any] | None = None


@dataclass(frozen=True)
class PairedLayout:
    """Validated paired storage layout linking a game-files half and a prefix half."""

    schema: int
    pair_id: str
    install: Half
    prefix: Half

    def half(self, role: Role) -> Half:
        return self.install if role == ROLE_INSTALL else self.prefix

    def halves(self) -> tuple[Half, Half]:
        return (self.install, self.prefix)


def new_pair_id() -> str:
    """Create a cryptographically random 32-hex pair identifier for one paired game (#2517)."""
    return secrets.token_hex(_PAIR_ID_BYTES)


def valid_pair_id(value: object) -> bool:
    """True when ``value`` is a well-formed 32-character lowercase hex pair identifier."""
    return (
        isinstance(value, str)
        and len(value) == 2 * _PAIR_ID_BYTES
        and all(ch in _HEX_CHARS for ch in value)
    )


def _abs_path(value: object) -> Path | None:
    """Absolute path without NUL bytes, or ``None`` if invalid."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        return None
    return Path(os.path.normpath(expanded))


def _setting(profile: Mapping[str, Any], key: str) -> str | None:
    value = profile.get(key)
    if isinstance(value, str) and value.strip() and "\x00" not in value:
        return value
    extra = profile.get("extra")
    if isinstance(extra, Mapping):
        nested = extra.get(key)
        if isinstance(nested, str) and nested.strip() and "\x00" not in nested:
            return nested
    return None


def _valid_proof(value: object) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    rec = folderproof.record_of(value.get("id"), value.get("token"))
    return rec


def _half_dict(
    role: Role,
    *,
    path: str | os.PathLike[str],
    folder: str | os.PathLike[str] | None,
    owned: bool,
    proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    path_str = os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(path))))
    folder_str = (
        os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(folder))))
        if folder is not None
        else None
    )
    entry: dict[str, Any] = {
        "role": role,
        "folder": folder_str,
        "path": path_str,
        "owned": bool(owned),
    }
    valid = _valid_proof(proof)
    if valid is not None:
        entry["proof"] = valid
    return entry


def build_layout(
    *,
    pair_id: str | None = None,
    install_path: str | os.PathLike[str],
    install_folder: str | os.PathLike[str] | None,
    install_owned: bool,
    prefix_path: str | os.PathLike[str],
    prefix_folder: str | os.PathLike[str] | None,
    prefix_owned: bool,
    install_proof: Mapping[str, Any] | None = None,
    prefix_proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a versioned schema-2 ``storage_layout`` dict for a paired game (#2517)."""
    pid = pair_id if valid_pair_id(pair_id) else new_pair_id()
    install_entry = _half_dict(
        ROLE_INSTALL,
        path=install_path,
        folder=install_folder,
        owned=install_owned,
        proof=install_proof,
    )
    prefix_entry = _half_dict(
        ROLE_PREFIX,
        path=prefix_path,
        folder=prefix_folder,
        owned=prefix_owned,
        proof=prefix_proof,
    )
    return {
        "schema": LAYOUT_SCHEMA,
        "mode": MODE_PAIRED,
        "pair_id": pid,
        "halves": {
            ROLE_INSTALL: install_entry,
            ROLE_PREFIX: prefix_entry,
        },
        "from": {
            "install_dir": install_entry["path"],
            "prefix": prefix_entry["path"],
        },
    }


def _proven_owned(profile: Mapping[str, Any], key: str, recorded_path: Path) -> bool:
    """True only when legacy provenance also proves Nadare owns ``key`` at ``recorded_path``.

    ``owned_paths[key]`` was saved resolved when Nadare made the folder; never re-resolve it
    or a symlink planted at the old path would match its own target (#2517, chaos FS-1).
    """
    if recorded_path.is_symlink():
        return False
    owned_trees = profile.get("owned_trees")
    if not isinstance(owned_trees, list) or key not in owned_trees:
        return False
    owned_paths = profile.get("owned_paths")
    if not isinstance(owned_paths, Mapping) or key not in owned_paths:
        return False
    recorded = _abs_path(owned_paths.get(key))
    if recorded is None:
        return False
    try:
        # A parent can now be a link even when the literal path is unchanged (#2517).
        return recorded == _real(recorded_path)
    except OSError:
        return False


def legacy_owned_dirs(
    install_folder: str | os.PathLike[str] | None,
    install_owned: bool,
    prefix_folder: str | os.PathLike[str] | None,
    prefix_owned: bool,
) -> list[str]:
    """Return ``owned_dirs`` for a paired profile only when BOTH halves are owned (#2517).

    Older Nadare builds treat a 1-entry ``owned_dirs`` as a single-folder game and overwrite
    its schema-2 ``nadare-game.json`` with schema 1 during ``backfill()``. Omitting
    ``owned_dirs`` when only one half is owned (while keeping ``storage_layout``,
    ``owned_trees``, ``owned_paths``, and ``location.folder = None``) prevents older builds
    from claiming or clobbering the lone owned wrapper.
    """
    dirs: list[str] = []
    if install_owned and install_folder is not None:
        dirs.append(os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(install_folder)))))
    if prefix_owned and prefix_folder is not None:
        pref_str = os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(prefix_folder))))
        if pref_str not in dirs:
            dirs.append(pref_str)
    return dirs if len(dirs) >= 2 else []


def _same_lexical_or_real(a: Path, b: Path) -> bool:
    if a == b:
        return True
    try:
        return _real(a) == _real(b)
    except OSError:
        return False


def parse_layout(profile: Mapping[str, Any]) -> PairedLayout | None:
    """Parse ``profile['storage_layout']`` structurally without requiring current keys to match."""
    raw = profile.get(LAYOUT_KEY)
    if not isinstance(raw, Mapping):
        return None
    if raw.get("schema") != LAYOUT_SCHEMA or raw.get("mode") != MODE_PAIRED:
        return None
    pair_id = raw.get("pair_id")
    if not valid_pair_id(pair_id):
        return None
    halves_raw = raw.get("halves")
    if not isinstance(halves_raw, Mapping):
        return None
    parsed: dict[Role, Half] = {}
    for role in ROLES:
        item = halves_raw.get(role)
        if not isinstance(item, Mapping) or item.get("role") != role:
            return None
        path = _abs_path(item.get("path"))
        if path is None:
            return None
        folder_raw = item.get("folder")
        folder: Path | None = None
        if folder_raw is not None:
            folder = _abs_path(folder_raw)
            if folder is None:
                return None
        key = ROLE_TO_KEY[role]
        # Legacy and imported paths stay unowned unless BOTH storage_layout and owned_trees/paths
        # agree on this exact half (#2517).
        claimed_owned = item.get("owned") is True
        owned = claimed_owned and _proven_owned(profile, key, path)
        # #2517 Only an absent key means a fresh install. Keep a damaged record
        # unmatchable so neither stamping nor removal can adopt a replacement.
        proof = (_valid_proof(item["proof"]) or {}) if "proof" in item else None
        # Keep lexical normalized paths on Half so symlink checks (is_symlink(), O_NOFOLLOW)
        # inspect the recorded path itself rather than its resolved target (#2517).
        parsed[role] = Half(
            role=role,
            key=key,
            path=path,
            folder=folder,
            owned=owned,
            proof=proof,
        )
    return PairedLayout(
        schema=LAYOUT_SCHEMA,
        pair_id=str(pair_id),
        install=parsed[ROLE_INSTALL],
        prefix=parsed[ROLE_PREFIX],
    )


def active_layout(profile: Mapping[str, Any]) -> PairedLayout | None:
    """Return the validated paired layout only when current ``install_dir`` and ``prefix`` match it.

    If an older Nadare build or a hand-edit moved either top-level path away from what
    ``storage_layout`` recorded, this returns ``None`` so stale ownership or pairing is
    never applied to an unrelated folder (#2517).
    """
    layout = parse_layout(profile)
    if layout is None:
        return None
    cur_install = _abs_path(_setting(profile, "install_dir"))
    cur_prefix = _abs_path(_setting(profile, "prefix") or _setting(profile, "wineprefix"))
    if cur_install is None or cur_prefix is None:
        return None
    raw_halves = profile[LAYOUT_KEY]["halves"]
    rec_install = _abs_path(raw_halves[ROLE_INSTALL].get("path"))
    rec_prefix = _abs_path(raw_halves[ROLE_PREFIX].get("path"))
    if rec_install is None or rec_prefix is None:
        return None
    if not _same_lexical_or_real(cur_install, rec_install):
        return None
    if not _same_lexical_or_real(cur_prefix, rec_prefix):
        return None
    return layout


def is_paired(profile: Mapping[str, Any]) -> bool:
    """True when ``profile`` has an active, validated schema-2 paired layout."""
    return active_layout(profile) is not None


def stamp_half(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Write a ``pair`` folderproof marker into ``path`` and return its JSON proof record."""
    target = Path(path)
    if target.is_symlink() or not target.is_dir():
        return None
    proof = folderproof.try_stamp(target, "pair")
    return proof.record() if proof is not None else None


def verify_half_proof(half: Half) -> bool:
    """True when ``half`` has a valid pair proof and the directory on disk still matches it.

    Uses :func:`folderproof.matches_remountable` so ``ntfs-3g``/USB ``st_dev`` changes across
    remounts do not strand a paired game while still rejecting symlinks, external replacements,
    and copied folders (#2517).
    """
    if half.proof is None:
        return False
    return folderproof.matches_remountable(half.path, "pair", half.proof)


def stamp_present_halves(profile: dict[str, Any]) -> bool:
    """Stamp any existing, unstamped half of a paired profile and store its proof.

    Returns True when ``profile`` changed. Never overwrites a mismatched existing proof
    (a mismatch signals an external replacement and must be caught, not blessed).
    """
    layout = active_layout(profile)
    if layout is None:
        return False
    raw = profile.get(LAYOUT_KEY)
    if not isinstance(raw, dict):
        return False
    halves = raw.get("halves")
    if not isinstance(halves, dict):
        return False
    changed = False
    for role in ROLES:
        half = layout.half(role)
        entry = halves.get(role)
        if not isinstance(entry, dict):
            continue
        if half.proof is not None:
            continue  # already pinned; never re-stamp over a potential replacement
        if entry.get("owned") is True and not half.owned:
            continue  # A redirected owned path is not a fresh import to stamp (#2517).
        if half.path.is_symlink() or not half.path.is_dir():
            continue
        record = stamp_half(half.path)
        if record is not None:
            entry["proof"] = record
            changed = True
    return changed


def is_split_eligible(kind: object) -> bool:
    """True for new-install kinds eligible for split storage (``direct-*`` kinds first, #2517)."""
    return isinstance(kind, str) and kind in directkinds.DIRECT_KINDS


def whole_on_linux_reason(kind: object) -> str:
    """Plain explanation for kinds that must stay whole on a Linux drive (#2517)."""
    if kind == "launcher-nikke":
        return (
            "NIKKE keeps its game files inside the Wine prefix, so the whole game "
            "must stay on a Linux drive."
        )
    if kind == "stove-czn":
        return (
            "Chaos Zero Nightmare keeps its game files inside the Wine prefix, so "
            "the whole game must stay on a Linux drive."
        )
    return ""


def is_game_files_only_drive(path: str | os.PathLike[str], *, library: bool = False) -> bool:
    """True when ``path`` is writable, reachable, and fails ONLY prefix checks (#2517).

    A read-only drive, unwritable folder, Flatpak-unreachable path, or inconclusive link
    probe returns False: those cannot even serve as a game-files library.
    """
    from . import execmount, flatpakfs, fstype, prefixguard

    folder = Path(path).expanduser()
    if flatpakfs.unreachable_reason(folder):
        return False
    if execmount.noexec_mount(folder) is not None:
        return False
    if fstype.write_problem(folder):
        return False
    # Check inconclusive link probe explicitly: never treat EROFS/unknown probe as game-files-only.
    kind = fstype.fs_type(folder)
    if kind not in fstype._NO_LINKS and kind not in fstype._HAS_LINKS:
        if fstype.links_work(folder) is None:
            return False
    return bool(prefixguard.destination_problem(folder, library=library))


def check_prefix_library(
    root: str | os.PathLike[str],
    *,
    is_default: bool = False,
    needed_bytes: int = PREFIX_MIN_FREE_BYTES,
) -> str | None:
    """Check whether ``root`` can hold a Wine prefix; returns a plain reason or ``None`` (#2517)."""
    from . import diskspace, execmount, flatpakfs, prefixguard

    base = Path(root).expanduser()
    probe_target = base if is_default else base / "Nadare"
    if not is_default and not base.is_dir():
        return f"{base} is not available right now."
    unreachable = flatpakfs.unreachable_reason(probe_target)
    if unreachable:
        return unreachable
    noexec = execmount.noexec_mount(probe_target)
    if noexec is not None:
        return execmount.message(noexec)
    problem = prefixguard.destination_problem(probe_target, library=not is_default)
    if problem:
        return problem
    if needed_bytes > 0:
        try:
            avail = diskspace.free_bytes(probe_target)
        except Exception as exc:  # noqa: BLE001
            return f"Cannot read free space for {base}: {exc}"
        required = diskspace.free_needed(needed_bytes)
        if avail < required:
            return (
                f"Not enough free space for the Wine prefix on {base}: "
                f"need about {diskspace.human_size(required)}, "
                f"{diskspace.human_size(avail)} free."
            )
    return None


def suggest_prefix_library(
    config: Any,
    *,
    exclude_path: str | os.PathLike[str] | None = None,
    needed_bytes: int = PREFIX_MIN_FREE_BYTES,
) -> tuple[Path, bool] | None:
    """Return ``(root, is_default)`` for the first suitable Linux library, or ``None`` (#2517).

    Tries the Default library first; if it is unsuitable or too small, tries other configured
    libraries. Never returns a drive that fails prefix checks.
    """
    from . import libraries

    default = libraries.default_root()
    excluded = _real(exclude_path) if exclude_path is not None else None
    for root in libraries.library_roots(config):
        is_def = root == default
        if excluded is not None and _real(root) == excluded:
            continue
        if check_prefix_library(root, is_default=is_def, needed_bytes=needed_bytes) is None:
            return root, is_def
    return None


def snapshot_for_record(profile: Mapping[str, Any]) -> dict[str, Any] | None:
    """Compact snapshot of ``storage_layout`` for ``location.record_is_current``."""
    raw = profile.get(LAYOUT_KEY)
    return copy.deepcopy(raw) if isinstance(raw, Mapping) else None


__all__ = [
    "KEY_TO_ROLE",
    "LAYOUT_KEY",
    "LAYOUT_SCHEMA",
    "MODE_PAIRED",
    "PREFIX_MIN_FREE_BYTES",
    "ROLE_INSTALL",
    "ROLE_PREFIX",
    "ROLE_TO_KEY",
    "ROLES",
    "Half",
    "PairedLayout",
    "Role",
    "active_layout",
    "build_layout",
    "check_prefix_library",
    "is_game_files_only_drive",
    "is_paired",
    "is_split_eligible",
    "legacy_owned_dirs",
    "new_pair_id",
    "parse_layout",
    "snapshot_for_record",
    "stamp_half",
    "stamp_present_halves",
    "suggest_prefix_library",
    "valid_pair_id",
    "verify_half_proof",
    "whole_on_linux_reason",
]
