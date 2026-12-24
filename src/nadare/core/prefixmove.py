# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Move a broken Wine prefix aside without ever deleting user data.

Pure filesystem helpers: no Qt, no network, and no destructive operation. The
old prefix is always renamed (kept) and a failed rebuild is rolled back.
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from . import folderproof, prefixguard

log = logging.getLogger(__name__)

#: Profile key of a rebuild in progress (#1490): written and saved BEFORE the old prefix is
#: renamed, cleared once the rebuild finished or was rolled back.
REBUILD_KEY = "prefix_rebuild"


class PrefixMoveError(RuntimeError):
    """The prefix could not be moved or restored safely."""


def _unique(parent: Path, stem: str) -> Path:
    """``parent/stem``, then ``stem-2``, ``stem-3``... when one already exists."""
    candidate = parent / stem
    if not candidate.exists():
        return candidate
    index = 2
    while True:
        candidate = parent / f"{stem}-{index}"
        if not candidate.exists():
            return candidate
        index += 1


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def backup_path(prefix: Path, now: datetime | None = None) -> Path:
    """A unique ``<prefix>.broken-<timestamp>`` path next to ``prefix``."""
    return _unique(prefix.parent, f"{prefix.name}.broken-{_stamp(now)}")


def failed_path(prefix: Path, now: datetime | None = None) -> Path:
    """A unique ``<prefix>.failed-<timestamp>`` path next to ``prefix``."""
    return _unique(prefix.parent, f"{prefix.name}.failed-{_stamp(now)}")


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError as exc:  # pragma: no cover - only on a broken cwd/link
        raise PrefixMoveError(f"could not resolve {path}: {exc}") from exc


def _refusal_reason(prefix: Path) -> str | None:
    """Why ``prefix`` must never be renamed away (``None`` when it is safe)."""
    if prefix == Path("/") or _resolve(prefix) == Path("/"):
        return "the filesystem root"
    home = _resolve(Path.home())
    resolved = _resolve(prefix)
    if resolved == home:
        return "your home folder"
    if resolved in home.parents:
        return "a folder that contains your home folder"
    return None


def move_aside(prefix: Path, backup: Path | None = None) -> Path:
    """Rename ``prefix`` to a unique ``.broken-<timestamp>`` sibling (or ``backup``).

    Same parent means same filesystem, so this is an atomic rename and never a
    copy or a delete. Returns the backup path.
    """
    _check_movable(prefix)
    backup = backup if backup is not None else backup_path(prefix)
    if os.path.lexists(backup):
        raise PrefixMoveError(f"could not move {prefix} aside: {backup} already exists")
    try:
        os.rename(prefix, backup)
    except OSError as exc:
        raise PrefixMoveError(
            f"could not move {prefix} aside: {exc}. Nothing was changed."
        ) from exc
    return backup


def _check_movable(prefix: Path) -> None:
    if prefix.is_symlink():
        raise PrefixMoveError(
            f"refusing to move {prefix}: it is a symlink. Point the profile at "
            "the real prefix folder first."
        )
    if not prefix.exists():
        raise PrefixMoveError(f"the Wine prefix {prefix} does not exist")
    reason = _refusal_reason(prefix)
    if reason is not None:
        raise PrefixMoveError(f"refusing to move {prefix}: it is {reason}")
    if not prefixguard.is_wine_prefix(prefix) and any(
        entry.name not in folderproof.MARKER_NAMES for entry in prefix.iterdir()  # ours (#2596)
    ):
        # A folder wrongly set as the prefix (Documents, a drive) holds the user's own files:
        # renaming it would make them look gone (#850).
        raise PrefixMoveError(
            f"refusing to move {prefix}: it does not look like a Wine prefix (no drive_c) and "
            "holds other files. Point the profile at the real prefix folder first."
        )


def _without(values: object, backup: str) -> list[object]:
    return [v for v in values if v != backup] if isinstance(values, list) else []


def begin_rebuild(ctx, prefix: Path, keep: list[Path]) -> Path:
    """Record the rebuild, save, then move ``prefix`` aside; returns the backup (#1490).

    The backup is in ``prefix_backups`` and the intent under :data:`REBUILD_KEY` before
    anything moves, so a process killed mid-rebuild leaves a recorded backup (removal keeps
    it) and :func:`finish_interrupted_rebuilds` can put the old prefix back.
    """
    _check_movable(prefix)
    # Device, inode and a marker token: after a crash only this very folder is put back, not
    # one that later got its inode number (folderproof; ext4 reuses them).
    try:
        proof = folderproof.stamp(prefix, "rebuild")
    except (OSError, ValueError) as exc:
        raise PrefixMoveError(f"could not mark the Wine prefix {prefix}: {exc}") from None
    backup = backup_path(prefix)
    recorded = str(_resolve(prefix.parent) / backup.name)
    profile, config = ctx.profile, ctx.config
    with config.locked():
        before = (profile.get("prefix_backups"), profile.get(REBUILD_KEY))
        backups = profile.get("prefix_backups")
        profile["prefix_backups"] = [*(backups if isinstance(backups, list) else []), recorded]
        profile[REBUILD_KEY] = {
            "prefix": str(prefix),
            "backup": recorded,
            **proof.record(),
            "keep": [str(path) for path in keep if path.is_absolute()],
        }
        try:
            config.save()
        except BaseException:
            _restore(profile, before)
            raise
    try:
        move_aside(prefix, backup)
    except BaseException:
        end_rebuild(ctx, backup, kept=False)
        raise
    return backup


def _restore(profile: dict, before: tuple[object, object]) -> None:
    for key, value in zip(("prefix_backups", REBUILD_KEY), before, strict=True):
        if value is None:
            profile.pop(key, None)
        else:
            profile[key] = value


def end_rebuild(ctx, backup: Path, *, kept: bool) -> None:
    """Forget the intent; ``kept=False`` (rolled back) drops the backup's entry too."""
    _forget(ctx.config, ctx.profile, str(_resolve(backup.parent) / backup.name), kept=kept)


def _forget(config, profile: dict, backup: str, *, kept: bool, save: bool = True) -> None:
    with config.locked():
        profile.pop(REBUILD_KEY, None)
        if not kept:
            remaining = _without(profile.get("prefix_backups"), backup)
            if remaining:
                profile["prefix_backups"] = remaining
            else:
                profile.pop("prefix_backups", None)
        if save:
            config.save()


def finish_interrupted_rebuilds(config) -> list[str]:
    """Put back the old prefix of every rebuild a killed process left (#1490); the caller saves.

    Only a backup that is still the very folder the rebuild renamed (same device and inode,
    and its marker holds the recorded token) is put back, with :func:`roll_back`: game files
    already moved into the new prefix go back into it, and the half-built prefix is parked as
    ``.failed-*`` (or removed when it holds no file). A profile another Nadare is working on is
    skipped. Anything that does not match is left alone with its record and recorded backup,
    which removal keeps.
    """
    from . import process  # noqa: PLC0415 - process imports a lot

    notes: list[str] = []
    for name, profile in list(config.profiles.items()):
        record = profile.get(REBUILD_KEY) if isinstance(profile, dict) else None
        if record is None:
            continue
        lock = process.OperationLock(name)
        try:
            lock.acquire()
        except process.ProfileLockError:
            continue  # being rebuilt right now, or no lock folder: try again later
        try:
            note = _finish_one(config, name, profile, record)
        finally:
            lock.release()
        if note:
            notes.append(note)
    return notes


def _finish_one(config, name: str, profile: dict, record: object) -> str:
    kept = "its record and the backup were kept (nothing was moved)"
    if not isinstance(record, dict):
        return f"{name}: an unfinished prefix rebuild could not be read; {kept}"
    prefix_text, backup_text = record.get("prefix"), record.get("backup")
    if not (isinstance(prefix_text, str) and isinstance(backup_text, str)
            and isinstance(record.get("id"), list) and len(record["id"]) == 2):
        return f"{name}: an unfinished prefix rebuild could not be read; {kept}"
    prefix, backup = Path(prefix_text), Path(backup_text)
    if not prefix.is_absolute() or not backup.is_absolute() or backup.parent != prefix.parent:
        return f"{name}: an unfinished prefix rebuild names odd folders; {kept}"
    if not os.path.lexists(backup):
        if folderproof.matches(prefix, "rebuild", record):
            # Killed before the rename: the prefix never moved.
            _forget(config, profile, backup_text, kept=False, save=False)
            return f"{name}: an interrupted prefix rebuild had not moved anything yet"
        return f"{name}: the old prefix of an interrupted rebuild is not at {backup}; {kept}"
    if not folderproof.matches(backup, "rebuild", record):
        # Also a b25 record (no token): nothing is moved on a proof that ext4 can fake.
        return f"{name}: {backup} is not the prefix the rebuild moved aside; {kept}"
    moved: list[Path] = []
    keep = record.get("keep")
    for text in keep if isinstance(keep, list) else []:
        if not isinstance(text, str):
            continue
        try:
            rel = Path(text).relative_to(prefix)
        except ValueError:
            continue
        if rel.parts and os.path.lexists(prefix / rel) and not os.path.lexists(backup / rel):
            moved.append(prefix / rel)
    try:
        roll_back(backup, prefix, moved)
    except PrefixMoveError as exc:
        return f"{name}: could not put back the old prefix ({exc}); {kept}"
    _forget(config, profile, backup_text, kept=False, save=False)
    return f"{name}: put back the Wine prefix an interrupted rebuild had moved aside"


def restore_inside(backup: Path, prefix: Path, keep: list[Path]) -> list[Path]:
    """Move the kept paths from ``backup`` back under the new ``prefix``.

    Only absolute paths inside the *original* prefix are considered; an
    existing destination is never overwritten. Returns the destinations moved.
    """
    moved: list[Path] = []
    for keep_path in keep:
        if not keep_path.is_absolute():
            continue
        try:
            rel = keep_path.relative_to(prefix)
        except ValueError:
            continue
        if not rel.parts:
            continue
        source = backup / rel
        destination = prefix / rel
        if not source.exists() or destination.exists():
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.rename(source, destination)
        except OSError as exc:
            raise PrefixMoveError(
                f"could not restore {destination} from {source}: {exc}"
            ) from exc
        moved.append(destination)
    return moved


def _has_non_folder_entry(root: Path) -> bool:
    """Whether anything below ``root`` is not a real folder (a file or a symlink)."""
    for dirpath, dirnames, filenames in os.walk(root):
        if filenames:
            return True
        for name in dirnames:
            if os.path.islink(os.path.join(dirpath, name)):
                return True
    return False


def delete_backup(config, name: str, path) -> Path:
    """Delete one recorded rebuild backup, refusing anything the removal dialog would.

    The path must still be in the profile's ``prefix_backups``, exist, sit next to
    the current prefix under its ``<prefix>.broken-*`` name and pass
    :func:`nadare.core.removal.tree_safety`. The recorded entry is dropped and the
    config saved. Returns the deleted path.
    """
    from . import removal

    target = Path(path).expanduser()
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError) as exc:
        raise PrefixMoveError(f"could not resolve {target}: {exc}") from exc
    with config.locked():  # runs off the GUI thread, which may save meanwhile
        trees = removal.removable_trees(config, name)
    tree = next(
        (
            item
            for item in trees
            if item.key.startswith("prefix_backup") and item.path in (target, resolved)
        ),
        None,
    )
    if tree is None:
        raise PrefixMoveError(f"{target} is not a recorded old prefix backup for {name}")
    if not tree.safe:
        raise PrefixMoveError(f"refusing to delete {target}: it {tree.reason}")
    try:
        # The same mount-aware deletion game removal uses: a personal folder or drive mounted
        # inside an old prefix must keep its contents (#946).
        outcome = removal._rmtree_safely(tree.path)
    except OSError as exc:
        raise PrefixMoveError(f"could not delete {target}: {exc}") from exc
    if outcome.mounts or outcome.leftovers:
        left = [f"{m} is a separate mounted drive, left alone" for m in outcome.mounts]
        left += [removal._leftover_warning(p, e) for p, e in outcome.leftovers]
        raise PrefixMoveError(
            f"{target} was only partly deleted ({'; '.join(left)}). "
            "The backup stays recorded; remove what is left by hand."
        )
    profile = config.profiles.get(name)
    if isinstance(profile, dict):
        values = profile.get("prefix_backups")
        if isinstance(values, list):
            remaining: list[object] = []
            for value in values:
                if isinstance(value, str):
                    try:
                        same = Path(value).expanduser().resolve() == resolved
                    except (OSError, RuntimeError):
                        same = False
                    if same:
                        continue
                remaining.append(value)
            with config.locked():
                profile["prefix_backups"] = remaining
                config.save()
    return tree.path


def roll_back(backup: Path, prefix: Path, moved: list[Path] | None = None) -> None:
    """Put ``backup`` back at ``prefix``, parking a half-built new prefix first.

    ``moved`` are the destinations :func:`restore_inside` already moved into the
    new prefix; they go back into ``backup`` first so the old prefix is whole
    again and the parked half-built one holds nothing of the user's. A parked
    folder that holds no regular file is removed: only empty folders remain.
    """
    for destination in moved or []:
        try:
            rel = destination.relative_to(prefix)
        except ValueError:
            continue
        target = backup / rel
        if not destination.exists() or target.exists():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(destination, target)
        except OSError as exc:
            raise PrefixMoveError(
                f"could not move {destination} back into the old prefix: {exc}. "
                f"The old prefix is still at {backup}."
            ) from exc
    parked: Path | None = None
    if prefix.exists() or prefix.is_symlink():
        parked = failed_path(prefix)
        try:
            os.rename(prefix, parked)
        except OSError as exc:
            raise PrefixMoveError(
                f"could not move the half-built prefix {prefix} aside: {exc}. "
                f"The old prefix is still at {backup}."
            ) from exc
    try:
        os.rename(backup, prefix)
    except OSError as exc:
        raise PrefixMoveError(
            f"could not put the old prefix back at {prefix}: {exc}. "
            f"It is still at {backup}."
        ) from exc
    if (
        parked is not None
        and not parked.is_symlink()
        and parked.is_dir()
        and not _has_non_folder_entry(parked)
    ):
        try:
            shutil.rmtree(parked)
        except OSError:
            pass  # tidy-up is best effort; the parked folder is still safe to keep
