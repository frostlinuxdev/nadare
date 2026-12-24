# SPDX-License-Identifier: GPL-3.0-or-later
"""Move a folder (a Wine prefix) to another place without risking the original.

On one disk it is a rename. Across disks the folder is copied next to its destination,
checked against the source, and only then renamed into place. The source is left alone
here; once the game points at the copy the caller removes it with :func:`remove_original`.
Symlinks are copied as links, never followed. ``move_tree`` deletes nothing except the
partial copy it made itself.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import diskspace, folderproof, fstype, pairedstorage, prefixmove, process, storage
from .backends import BackendError
from .events import Cancel

#: Left free on the destination disk besides the size of the copy.
SPACE_MARGIN = 1 << 30
PARTIAL_SUFFIX = ".nadare-partial"
CHUNK = 1 << 20


class RelocateError(RuntimeError):
    """The move was refused or failed; nothing of the user's was changed."""


@dataclass(frozen=True)
class Moved:
    renamed: bool
    kept_old: Path | None


def _nearest_existing(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return Path("/")


def _same_device(src: Path, dst: Path) -> bool:
    return os.stat(src).st_dev == os.stat(_nearest_existing(dst.parent)).st_dev


def _walk_error(exc: OSError) -> None:
    """``os.walk`` hides a folder it cannot list; a move must not, or the copy would "verify"."""
    raise exc


def _summary(root: Path) -> tuple[int, int, int, int, int]:
    """``(files, dirs, links, bytes, newest mtime)`` below ``root``.

    Only regular files, folders and symlinks count: a FIFO, socket or device is never copied.
    """
    files = dirs = links = size = newest = 0
    for current, names, filenames in os.walk(root, followlinks=False, onerror=_walk_error):
        for name in list(names):
            path = Path(current, name)
            if path.is_symlink():
                links += 1
                names.remove(name)  # a link to a directory is still just a link
            else:
                dirs += 1
        for name in filenames:
            info = os.lstat(Path(current, name))
            if stat.S_ISLNK(info.st_mode):
                links += 1
            elif stat.S_ISREG(info.st_mode):
                files += 1
                size += info.st_size
                newest = max(newest, info.st_mtime_ns)
    return files, dirs, links, size, newest


def check_file_sizes(src: Path, folder: Path) -> None:
    """Refuse to copy ``src`` to ``folder`` when a file is too big for that drive (FAT32)."""
    if fstype.max_file_size(folder) is None:
        return
    try:
        sizes = [(name, info[0]) for name, info in _inventory(src).items()]
        diskspace.check_file_sizes(folder, sizes)
    except BackendError as exc:
        raise RelocateError(str(exc)) from exc
    except OSError as exc:
        raise RelocateError(f"Could not read {src}: {exc}") from exc


def _inventory(root: Path) -> dict[str, tuple[int, int]]:
    """``{relative path: (bytes, mtime_ns)}`` for every regular file below ``root``.

    The summary's single newest mtime cannot see a same-size file rewritten with a timestamp
    below the newest one in the tree (#915), so the move compares each file.
    """
    found: dict[str, tuple[int, int]] = {}
    for current, names, filenames in os.walk(root, followlinks=False, onerror=_walk_error):
        names[:] = [n for n in names if not Path(current, n).is_symlink()]
        for name in filenames:
            path = Path(current, name)
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode):
                found[path.relative_to(root).as_posix()] = (info.st_size, info.st_mtime_ns)
    return found


def _check(src: Path, dst: Path) -> None:
    for label, path in (("move", src), ("destination", dst)):
        if path == Path("/"):
            raise RelocateError(f"Refusing to use the filesystem root as the {label}.")
    if not src.is_dir() or src.is_symlink():
        raise RelocateError(f"{src} is not a folder.")
    reason = prefixmove._refusal_reason(src)  # noqa: SLF001 - same package, same rules
    if reason:
        raise RelocateError(f"Refusing to move {reason}.")
    real_src, real_dst = src.resolve(), dst.resolve()
    if real_dst == real_src or real_src in real_dst.parents:
        raise RelocateError("The new place is inside the folder being moved.")
    if real_dst in real_src.parents:
        raise RelocateError("The new place contains the folder being moved.")
    if dst.exists() or dst.is_symlink():
        raise RelocateError(f"{dst} already exists. Pick a place that does not exist yet.")


def _copy(
    src: Path,
    partial: Path,
    total: int,
    cancel: Cancel | None,
    progress: Callable[[int, int], None] | None,
) -> None:
    """Copy ``src`` into ``partial``, an empty folder the caller just made.

    Returns ``{relative path: sha256}`` of every regular file as it was read, so the caller
    can check the copy's bytes, not only its sizes (#1366 A10).
    """
    done = 0
    digests: dict[str, str] = {}
    dir_stats: list[tuple[Path, Path]] = [(src, partial)]
    for current, names, filenames in os.walk(src, followlinks=False, onerror=_walk_error):
        rel = Path(current).relative_to(src)
        target_dir = partial / rel
        for name in list(names):
            path = Path(current, name)
            if path.is_symlink():
                os.symlink(os.readlink(path), target_dir / name)
                names.remove(name)
            else:
                (target_dir / name).mkdir()
                dir_stats.append((path, target_dir / name))
        for name in filenames:
            path, target = Path(current, name), target_dir / name
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                os.symlink(os.readlink(path), target)
                continue
            if not stat.S_ISREG(mode):
                continue  # FIFO, socket or device: opening it could block forever
            # #2517 The checkpoint already wrote this marker. Never truncate it, even
            # briefly. The read-back digest still has to match the source.
            if current == str(src) and name in folderproof.MARKER_NAMES and target.exists():
                with open(path, "rb") as reader:
                    digests[name] = hashlib.file_digest(reader, "sha256").hexdigest()
                done += os.lstat(path).st_size
                continue
            digest = hashlib.sha256()
            with open(path, "rb") as reader, open(target, "wb") as writer:
                while chunk := reader.read(CHUNK):
                    digest.update(chunk)
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    writer.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total)
            shutil.copystat(path, target)
            digests[path.relative_to(src).as_posix()] = digest.hexdigest()
    # Folder modes last: a read-only source folder must stay writable while it is filled.
    for source_dir, target_dir in reversed(dir_stats):
        shutil.copystat(source_dir, target_dir)
    if progress is not None:
        progress(total, total)
    return digests


def _digests(root: Path) -> dict[str, str]:
    """``{relative path: sha256}`` of every regular file below ``root`` (links not followed)."""
    found: dict[str, str] = {}
    for current, names, filenames in os.walk(root, followlinks=False, onerror=_walk_error):
        names[:] = [n for n in names if not Path(current, n).is_symlink()]
        for name in filenames:
            path = Path(current, name)
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            found[path.relative_to(root).as_posix()] = _file_digest(path)
    return found


def _remove_partial(partial: Path) -> None:
    """Delete the copy this call made, including folders it already made read-only."""

    def make_writable(func, path, exc_info):  # noqa: ANN001 - shutil's callback signature
        try:
            os.chmod(os.path.dirname(path) or ".", 0o700)
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass

    shutil.rmtree(partial, onexc=make_writable)


def discard_copy(path: Path, role: str, proof: Mapping[str, Any]) -> bool:
    """Delete a copy that is still the recorded folder; ``True`` when it is gone (#2517).

    The opened folder is checked, so a path swap cannot redirect the delete, and its marker
    goes last, so a delete that is stopped can go on at the next start.
    """
    from . import removal  # removal reaches relocate through other modules: import late

    try:
        with removal.pinned_tree(path) as tree:
            # The final component must be a directory for O_NOFOLLOW, not the fd link.
            if not folderproof.matches(f"{tree.handle}/.", role, proof):
                return False
            outcome = tree.delete(keep_marker=folderproof.marker_name(role), unlock=True)
            return not (outcome.mounts or outcome.leftovers or os.path.lexists(path))
    except OSError:
        return False


def discard_unstarted_partial(partial: Path, role: str, token: str) -> bool:
    """Remove a partial that holds nothing but this move's own marker (#2650).

    That is what a stop between making the folder and recording it leaves. Only marker files
    are unlinked and the folder goes with a plain ``rmdir``, so a folder with anything else in
    it stays, whoever made it.
    """
    from . import removal  # removal reaches relocate through other modules: import late

    marker = folderproof.marker_name(role)
    try:
        with removal.pinned_tree(partial) as tree:
            names = os.listdir(tree.handle)
            if any(n != marker and not folderproof.is_unfinished_marker(n, role) for n in names):
                return False
            if marker in names and folderproof.read_token(f"{tree.handle}/.", role) != token:
                return False
            for name in names:
                os.unlink(tree.handle / name)
            os.rmdir(partial)
            return True
    except OSError:
        return False


def move_tree(
    src: Path,
    dst: Path,
    *,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
    journal: dict[str, Any] | None = None,
    checkpoint: Callable[[], None] | None = None,
    on_partial: Callable[[Path], bool | None] | None = None,
) -> Moved:
    """Move ``src`` to ``dst`` (which must not exist yet).

    ``on_partial`` gets the empty folder of a copy to another disk before any file is in it.
    When a later step fails, the caller removes that folder; returning ``False`` leaves the
    removal here.
    """
    src, dst = Path(src), Path(dst)
    _check(src, dst)
    if journal is not None:
        _check_move_identity(journal, src, dst)
    if cancel is not None:
        cancel.raise_if_cancelled()  # a Cancel before anything moved changes nothing (#1366)
    try:
        same_device = _same_device(src, dst)
    except OSError as exc:
        raise RelocateError(f"Could not move {src}: {exc}") from exc
    if same_device:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(dst):
                raise RelocateError(f"{dst} appeared; nothing was replaced.")
            os.rename(src, dst)
            return Moved(renamed=True, kept_old=None)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise RelocateError(f"Could not move {src}: {exc}") from exc
            # A same-device name can still refuse EXDEV (bind mount, btrfs subvolume):
            # fall through to the verified copy path below.

    try:
        before = _summary(src)
        files_before = _inventory(src)
    except OSError as exc:
        raise RelocateError(f"Could not read {src}: {exc}") from exc
    size = before[3]
    try:
        free = diskspace.free_bytes(_nearest_existing(dst.parent))
    except Exception as exc:  # noqa: BLE001 - BackendError/OSError: refuse, do not guess
        raise RelocateError(f"Could not read the free space at {dst.parent}: {exc}") from exc
    if free < size + SPACE_MARGIN:
        raise RelocateError(
            f"Not enough space at {dst.parent}: needs about "
            f"{diskspace.human_size(size + SPACE_MARGIN)}, "
            f"{diskspace.human_size(free)} free."
        )
    check_file_sizes(src, dst.parent)
    try:
        # Only now: a Move refused for space must not leave an empty <library>/Nadare (#1366).
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RelocateError(f"Could not move {src}: {exc}") from exc
    partial = dst.with_name(dst.name + PARTIAL_SUFFIX)
    if partial.exists() or partial.is_symlink():
        raise RelocateError(f"{partial} is left over from an earlier move; remove it first.")
    created = False
    partial_identity = None
    try:
        try:
            partial.mkdir()
        except FileExistsError:  # not ours: never clean it up
            raise RelocateError(f"{partial} appeared while starting; nothing changed.") from None
        created = True
        partial_identity = _identity(partial)
        if on_partial is not None:
            # #2517 From this checkpoint the journal owns mount-aware cleanup on failure.
            created = on_partial(partial) is False
        if journal is not None:
            record_partial(journal, partial)
            if checkpoint is not None:
                checkpoint()  # durable proof of this particular partial before copying
            _check_move_identity(journal, src, dst)
        read = _copy(src, partial, size, cancel, progress)
        after = _summary(src)
        if after != before or _inventory(src) != files_before:
            raise RelocateError(
                "Files changed while they were being copied. Close the game and try again."
            )
        copied = _inventory(partial)
        if _summary(partial)[:4] != before[:4] or {
            name: info[0] for name, info in copied.items()
        } != {name: info[0] for name, info in files_before.items()}:
            raise RelocateError("The copy could not be verified against the original.")
        if _digests(partial) != read:
            # Same names and sizes, other bytes: a bad disk, cable or driver (#1366 A10).
            raise RelocateError(
                "The copy could not be verified against the original: its contents differ. "
                "The original was not touched."
            )
        if os.path.lexists(dst):
            raise RelocateError(f"{dst} appeared while copying; nothing was replaced.")
        if _identity(partial) != partial_identity:
            raise RelocateError("The unfinished copy changed identity; it was kept.")
        if journal is not None:
            _check_move_identity(journal, src, dst)
        # The read-back above came from memory: put the copy on disk before it becomes the
        # game's folder, or a power cut can leave zeros that the next start's size-and-time
        # check accepts before it deletes the original (audit 11-30 P09 F5).
        os.sync()
        os.rename(partial, dst)
    except BaseException as exc:
        if created and partial_identity is not None and _identity(partial) == partial_identity:
            # Only the copy this call made. A recorded one keeps its marker to the end: a stop
            # during this clean-up then leaves a folder the next start still knows (#2674).
            proof = None
            if journal is not None:
                proof = folderproof.record_of(
                    _record_id(journal, "partial_id"), journal.get("token")
                )
            if proof is None:
                _remove_partial(partial)
            else:
                discard_copy(partial, "move", proof)
        if isinstance(exc, OSError):
            raise RelocateError(f"Could not copy {src}: {exc}") from exc
        raise
    return Moved(renamed=False, kept_old=src)


#: Written by Nadare into the new game folder after the copy (libraries.sync_game): not part
#: of the comparison, or the original of a moved game folder would always be kept (review A4).
#: Nadare's proof markers (:mod:`folderproof`) are its own too: the original carries one the
#: copy does not.
_OWN_FILES = frozenset({"nadare-game.json", ".nadare-game.json.tmp"}) | folderproof.MARKER_NAMES


def _sizes(root: Path) -> dict[str, int]:
    """Names and sizes, as the move checks its copy (a copy need not keep timestamps)."""
    return {
        name: info[0] for name, info in _inventory(root).items() if name not in _OWN_FILES
    }


def _stamps(root: Path) -> dict[str, tuple[int, int]]:
    return {name: info for name, info in _inventory(root).items() if name not in _OWN_FILES}


#: FAT and exFAT keep modification times in 2 s steps (#1366 A10).
_COARSE_NS = 2_000_000_000


def _written_after_copy(old_ns: int, new_ns: int) -> bool:
    """Whether the original's file is newer than its copy: written after the copy was made.

    The copy keeps each file's time (``copystat``). A newer copy is fine (the game already runs
    from the new place); a newer original holds writes the copy lacks. A coarse disk (FAT,
    exFAT: whole seconds, 2 s steps) rounds the copy's time, so within one step is not newer.
    """
    if old_ns <= new_ns:
        return False
    rounded = new_ns % 1_000_000_000 == 0
    return not (rounded and old_ns - new_ns < _COARSE_NS)


def _same_files(old: dict[str, tuple[int, int]], new: dict[str, tuple[int, int]]) -> bool:
    """Same names and sizes, and no original file written since the copy (#1366 A10).

    The bytes were checked when the copy was made, so a same-size write to the original
    afterwards shows only as a newer time; it must not be deleted with the original.
    """
    if old.keys() != new.keys():
        return False
    return all(
        old[n][0] == new[n][0] and not _written_after_copy(old[n][1], new[n][1]) for n in old
    )


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as reader:
        while chunk := reader.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _marked_ns(old: Path) -> int | None:
    """When Nadare marked ``old`` as an original, by its own drive's clock; ``None`` unmarked."""
    try:
        return os.lstat(old / folderproof.marker_name("original")).st_ctime_ns
    except OSError:
        return None


def _changed_since_marked(path: Path, marked: int | None) -> bool:
    # The change time: a restored backup can bring back an old modification time, not this.
    return marked is not None and os.lstat(path).st_ctime_ns > marked + _COARSE_NS


def _same_contents(old: Path, new: Path) -> bool:
    """Whether every file the copy has not rewritten since still holds the original's bytes.

    After a crash or power cut the copy can have the right names, sizes and times and still
    have lost its data (#2594). A copy with a newer time was written by the game: not compared,
    unless the original was written to as well after Nadare marked it (#2668). Neither is then the
    other's older version.
    """
    before, after = _stamps(old), _stamps(new)
    marked = _marked_ns(old)
    return before.keys() <= after.keys() and all(
        (
            after[name][1] > before[name][1] + _COARSE_NS
            and not _changed_since_marked(old / name, marked)
        )
        or _file_digest(old / name) == _file_digest(new / name)
        for name in before
    )


def _links(root: Path) -> dict[str, str]:
    """``{relative path: link text}`` for every symlink below ``root`` (never followed)."""
    found: dict[str, str] = {}
    for current, names, filenames in os.walk(root, followlinks=False, onerror=_walk_error):
        for name in [*names, *filenames]:
            path = Path(current, name)
            if path.is_symlink():
                found[path.relative_to(root).as_posix()] = os.readlink(path)
    return found


def _stays_inside(link: Path, link_text: str, real_root: Path) -> bool:
    """Whether a relative link at ``link`` resolves inside ``real_root`` (its own folder)."""
    try:
        target = Path(os.path.realpath(os.path.join(link.parent, link_text)))
    except (OSError, ValueError):
        return False
    return target == real_root or real_root in target.parents


def _reaches(link: Path, link_text: str, real_root: Path) -> bool:
    """Whether the link at ``link`` leads into ``real_root`` by any route (round 2, C2).

    The spelling can differ (``/home`` vs ``/var/home``, a relative path climbing back), so
    the place it names is resolved, from the link's own folder.
    """
    try:
        target = Path(os.path.realpath(os.path.join(link.parent, link_text)))
    except (OSError, ValueError):
        return True  # cannot tell: keep the original
    return target == real_root or real_root in target.parents


def _points_into(link_text: str, root: Path) -> bool:
    """Whether an absolute link text names ``root`` or something inside it."""
    if not os.path.isabs(link_text):
        return False
    target = Path(os.path.normpath(link_text))
    return target == root or root in target.parents


@dataclass(frozen=True)
class OriginalRemoval:
    removed: bool
    reason: str = ""


_PairedProofs = tuple[dict[str, Any], dict[str, Any]]


def remove_original(
    old: Path,
    new: Path,
    *,
    paired_proofs: _PairedProofs | None = None,
    recheck: bool = False,
) -> OriginalRemoval:
    """Delete ``old`` after a verified copy to ``new`` (Move moves).

    Call it only once the profile points at ``new``. The original goes only while ``new``
    still matches it file for file (names, kinds and sizes); overlapping folders and a link
    as the original are refused. ``recheck`` also compares the contents: for a clean-up left from
    an earlier run, whose copy was checked before a crash (#2594), and lets the original have
    fewer files than the copy. Mounted drives inside ``old`` are left alone and reported.
    Never raises: the game already runs from ``new``, so a refusal only leaves a copy behind.
    """
    from . import removal  # removal reaches relocate through other modules: import late

    old, new = Path(old), Path(new)
    try:
        if old.is_symlink() or not old.is_dir():
            return OriginalRemoval(False, f"{old} is not a folder Nadare can remove.")
        if new.is_symlink() or not new.is_dir():
            return OriginalRemoval(False, f"{new} is missing, so the original was kept.")
        real_old, real_new = old.resolve(), new.resolve()
        if (
            real_old == real_new
            or real_old in real_new.parents
            or real_new in real_old.parents
        ):
            return OriginalRemoval(False, "The two folders overlap, so nothing was removed.")
        links = _links(new)
        stamps, new_stamps, old_links, new_links = _stamps(old), _stamps(new), _links(old), links
        if recheck:
            # An earlier run may have been stopped while it deleted the original: what is left
            # of it has to be in the copy, not the other way round.
            new_stamps = {name: new_stamps[name] for name in stamps if name in new_stamps}
            new_links = {name: links[name] for name in old_links if name in links}
        if (
            not _same_files(stamps, new_stamps)
            or old_links != new_links
            or (recheck and not _same_contents(old, new))
        ):
            return OriginalRemoval(
                False, f"The copy at {new} does not match the original, so it was kept."
            )
        escaping = [
            name
            for name, text in old_links.items()
            if not os.path.isabs(text) and not _stays_inside(old / name, text, real_old)
        ]
        if escaping:
            # A relative link that led out of the folder now leads somewhere else from the
            # copy's place: the copy is not the same game (storage review round 3, B-F1).
            return OriginalRemoval(
                False,
                f"{escaping[0]} is a link that leads out of the folder, so the original was kept.",
            )
        inward = [
            name
            for name, text in links.items()
            if _points_into(text, old)
            or _points_into(text, real_old)
            or _reaches(new / name, text, real_old)
        ]
        if inward:
            # A link copied as-is still names the old place: deleting it would leave the copy
            # (and maybe the game's own paths through it) pointing at nothing (review A2).
            return OriginalRemoval(
                False,
                f"{inward[0]} in the copy is a link into the original, so the original was kept.",
            )
        # The copy's bytes may still be only in memory: a power cut after the delete would
        # leave neither (storage review round 2, C1).
        os.sync()
        with removal.pinned_tree(old) as tree:
            # #2517 Either drive could change during comparison or the disk flush.
            if paired_proofs is not None and not (
                folderproof.matches(f"{tree.handle}/.", "original", paired_proofs[0])
                and folderproof.matches(new, "move", paired_proofs[1])
            ):
                return OriginalRemoval(False)
            # The mark goes last: the next start only goes on with a folder that has it.
            outcome = tree.delete(keep_marker=folderproof.marker_name("original"))
    except OSError as exc:
        return OriginalRemoval(False, f"Could not remove {old}: {exc}")
    if outcome.mounts or outcome.leftovers:
        left = [str(p) for p in outcome.mounts] + [str(p) for p, _exc in outcome.leftovers]
        return OriginalRemoval(
            False, "Some of the original could not be removed: " + ", ".join(left)
        )
    return OriginalRemoval(True)


#: Originals a Move still has to delete, saved with the new location in one write so a crash
#: in between cannot strand them (storage review round 2, C4): ``[[old, new], ...]``.
PENDING_ORIGINALS = "move_originals_pending"


def with_pending_original(
    changes: dict[str, Any],
    profile: Mapping[str, Any],
    old: Path,
    new: Path,
    *,
    copy_proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``changes`` plus ``[old, new]`` added to the profile's pending originals."""
    current = profile.get(PENDING_ORIGINALS)
    entries = [list(e) for e in current if _entry(e)] if isinstance(current, list) else []
    entry: list[Any] = [str(old), str(new)]
    # Device and inode alone are reused by ext4 for a later folder at that path: the original
    # gets a marker too, and without one the entry is never acted on (folderproof).
    proof = folderproof.try_stamp(old, "original")
    if proof is not None:
        entry += [proof.dev, proof.ino, proof.token]
        if copy_proof is not None:
            # #2517 Older versions skip six-field entries. They cannot verify the copy.
            entry.append(dict(copy_proof))
    entries.append(entry)
    return {**changes, PENDING_ORIGINALS: entries}


def _identity(folder: Path) -> tuple[int, int] | None:
    """``(device, inode)`` of ``folder`` itself (not followed through a link).

    Only for checks within one running Move: a record kept across a restart needs a
    :class:`folderproof.Proof` (ext4 reuses inode numbers).
    """
    return folderproof.identity(folder)


def _entry(value: Any) -> bool:
    """Paths, optional original identity and marker, then a paired copy proof (#2517)."""
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 4, 5, 6):
        return False
    paths_ok = all(isinstance(v, str) and v.strip() and "\x00" not in v for v in value[:2])
    ids_ok = all(isinstance(v, int) and not isinstance(v, bool) for v in value[2:4])
    token_ok = len(value) < 5 or folderproof.valid_token(value[4])
    return paths_ok and ids_ok and token_ok and (len(value) < 6 or isinstance(value[5], dict))


def _proven(entry: Any) -> dict[str, Any] | None:
    """The proof record of a pending original, or ``None`` (never acted on)."""
    if not _entry(entry) or len(entry) < 5:
        return None
    return folderproof.record_of(entry[2:4], entry[4])


def _game_places(profile: Mapping[str, Any]) -> list[Path]:
    places: list[Path] = []
    values: list[Any] = [profile.get("prefix"), profile.get("install_dir")]
    dirs = profile.get("owned_dirs")
    if isinstance(dirs, list):
        values += dirs
    for value in values:
        if isinstance(value, str) and value.strip() and "\x00" not in value:
            try:
                places.append(Path(os.path.expanduser(value)).resolve())
            except (OSError, ValueError):
                continue
    return places


def pending_originals(config: Any) -> list[tuple[str, Path, Path]]:
    """``(profile, old, new)`` to delete now, only where ``new`` is where the game lives.

    One whose copy is on an unplugged drive is left for a later start.

    The record is in the config, which anyone can edit: an entry whose copy is not the game's
    own prefix, game folder or game folder home is never acted on.
    """
    return [
        (name, old, new)
        for name, profile in config.profiles.items()
        if isinstance(profile, Mapping)
        for old, new in _pending_for_profile(profile)
        if not drive_away(new)
    ]


def originals_left(profile: Mapping[str, Any]) -> list[Path]:
    """Originals a Move has not deleted yet, for an Uninstall that forgets their record."""
    entries = profile.get(PENDING_ORIGINALS)
    found = []
    for entry in entries if isinstance(entries, list) else []:
        proof = _proven(entry)
        if proof is None:
            continue
        old = Path(os.path.expanduser(entry[0]))
        if folderproof.matches(old, "original", proof) or drive_away(old):
            found.append(old)
    return found


def _pending_for_profile(
    profile: Mapping[str, Any],
) -> dict[tuple[Path, Path], _PairedProofs | None]:
    """Recheck both folders when a queued paired cleanup actually runs (#2517)."""
    entries = profile.get(PENDING_ORIGINALS)
    if not isinstance(entries, list):
        return {}
    places = _game_places(profile)
    found: dict[tuple[Path, Path], _PairedProofs | None] = {}
    for entry in entries:
        proof = _proven(entry)
        if proof is None:
            continue
        old, new = (Path(os.path.expanduser(v)) for v in entry[:2])
        if len(entry) == 6:
            if pairedstorage.LAYOUT_KEY not in profile or not folderproof.matches(
                new, "move", entry[5]
            ):
                continue
        elif pairedstorage.LAYOUT_KEY in profile:
            continue  # #2517 Older paired records cannot prove the copy survived.
        try:
            if new.resolve() in places and folderproof.matches(old, "original", proof):
                found[old, new] = (proof, entry[5]) if len(entry) == 6 else None
        except (OSError, ValueError):
            continue
    return found


def drive_away(*folders: Path) -> bool:
    """Whether one of ``folders`` is missing because its drive is not there now.

    A pending original waits for both drives: a missing folder alone does not say that the
    original was deleted, or that the copy is lost.
    """
    return any(
        not os.path.lexists(folder) and storage._drive_looks_gone(folder) for folder in folders
    )


def remove_paired_original(
    profile: Mapping[str, Any], old: Path, new: Path, *, recheck: bool = False
) -> OriginalRemoval:
    """Only a committed pair with two strict proofs can authorize cleanup (#2517)."""
    proofs = _pending_for_profile(profile).get((old, new))
    if proofs is None:
        return OriginalRemoval(False)
    return remove_original(old, new, paired_proofs=proofs, recheck=recheck)


def prune_pending_originals(profile: dict[str, Any]) -> bool:
    """Drop entries whose original is gone (or damaged ones); ``True`` when it changed.

    An original on an unplugged drive is not gone: its entry stays until the drive is back.
    """
    entries = profile.get(PENDING_ORIGINALS)
    if entries is None:
        return False
    kept = []
    if isinstance(entries, list):
        for entry in entries:
            # Entries without the folder's proof (b25 and older) are never acted on: drop them.
            if _proven(entry) is None:
                continue
            old = Path(os.path.expanduser(entry[0]))
            if os.path.lexists(old) or drive_away(old):
                kept.append(list(entry))
    if kept:
        if kept == entries:
            return False
        profile[PENDING_ORIGINALS] = kept
    else:
        profile.pop(PENDING_ORIGINALS, None)
    return True


def forget_pending_original(profile: dict[str, Any], old: Path) -> bool:
    """Drop ``old`` from the profile's pending originals; ``True`` when it changed."""
    entries = profile.get(PENDING_ORIGINALS)
    if not isinstance(entries, list):
        return False
    kept = [list(e) for e in entries if _entry(e) and Path(os.path.expanduser(e[0])) != Path(old)]
    if len(kept) == len(entries):
        return False
    if kept:
        profile[PENDING_ORIGINALS] = kept
    else:
        profile.pop(PENDING_ORIGINALS, None)
    return True


#: A Move in progress, saved before anything is moved (#1366 B-F2): ``{"from": .., "to": ..}``.
#: A crash between the move and the profile save left the game pointing at a folder that was
#: gone; the next start finishes it with :func:`finish_interrupted_moves`.
MOVE_IN_PROGRESS = "move_in_progress"


def begin_move(profile: dict[str, Any], src: Path, dst: Path) -> None:
    """Record a Move about to start (the caller saves the config before moving)."""
    anchor = _nearest_existing(Path(dst).parent).absolute()
    # The marker travels with the folder (a rename) or is copied with it, so the next start can
    # tell the moved folder from one that later got its inode number (folderproof). Without it
    # (a read-only folder) the record still guards this Move but proves nothing after a crash.
    proof = folderproof.try_stamp(Path(src), "move")
    profile[MOVE_IN_PROGRESS] = {
        "from": str(src), "to": str(dst),
        "source_id": [proof.dev, proof.ino] if proof else list(_identity(Path(src)) or ()),
        "anchor": str(anchor), "anchor_id": list(_identity(anchor.resolve()) or ()),
        **({"token": proof.token} if proof else {}),
    }


def end_move(profile: dict[str, Any]) -> bool:
    """Forget the Move record (done, refused or failed); ``True`` when there was one."""
    return profile.pop(MOVE_IN_PROGRESS, None) is not None


def _repoint(value: Any, old: Path, new: Path) -> None:
    """Rewrite stored paths under ``old`` to the same place under ``new``, in place."""
    items = value.items() if isinstance(value, dict) else enumerate(value)
    for key, item in list(items):
        if key == storage.REMOVED_HERE_KEY and isinstance(item, list):
            # A missing-drive override must never be granted to the destination.
            value[key] = [
                v for v in item if not isinstance(v, str) or not Path(v).is_relative_to(old)
            ]
        elif isinstance(item, str) and item.strip() and "\x00" not in item:
            try:
                path = Path(os.path.expanduser(item))
                if path == old or old in path.parents:
                    value[key] = str(new / path.relative_to(old))
            except (OSError, ValueError):
                continue
        elif isinstance(item, (dict, list)):
            _repoint(item, old, new)


def _record_id(record: Mapping[str, Any], key: str) -> tuple[int, int] | None:
    value = record.get(key)
    if (isinstance(value, list) and len(value) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in value)):
        return value[0], value[1]
    return None


def _anchor_matches(record: Mapping[str, Any]) -> bool:
    value = record.get("anchor")
    identity = _record_id(record, "anchor_id")
    try:
        return (isinstance(value, str) and bool(value) and "\x00" not in value
                and identity is not None and _identity(Path(value).resolve()) == identity)
    except (OSError, RuntimeError, ValueError):
        return False  # an unavailable or looping alias is ambiguous, not a startup failure


def _check_move_identity(record: Mapping[str, Any], src: Path, dst: Path) -> None:
    identity = _record_id(record, "source_id")
    if (record.get("from") != str(src) or record.get("to") != str(dst)
            or identity is None or _identity(src) != identity or not _anchor_matches(record)):
        raise RelocateError("A folder or drive changed before the Move; nothing was moved.")


def record_partial(record: dict[str, Any], partial: Path) -> None:
    """Record only the actual partial this Move created, never a guessed name.

    The partial gets the Move's marker first (the source has carried it since
    :func:`begin_move`, so the finished copy holds the same file): the next start removes or
    adopts the partial only on that proof, not on an inode number ext4 may hand on.
    """
    token = record.get("token")
    try:
        if folderproof.valid_token(token):
            proof = folderproof.stamp(partial, "move", token)
            identity: tuple[int, int] | None = (proof.dev, proof.ino)
        else:
            identity = _identity(partial)
    except (OSError, ValueError):
        identity = None
    if identity is None:
        raise RelocateError("The unfinished copy is no longer the folder this Move created.")
    record["partial_id"] = list(identity)


def _in_use(profiles: Mapping[str, Any], folder: Path) -> bool:
    """Whether any game's settings name ``folder`` or a place in or above it."""
    from . import relink  # relink imports this module

    for profile in profiles.values():
        if not isinstance(profile, Mapping):
            continue
        for key in ("install_dir", "prefix", "wineprefix"):
            text = profile.get(key)
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                used, real = relink._absolute(text).resolve(), folder.resolve()
            except (OSError, RuntimeError, ValueError):
                return True  # unknown means used
            if used == real or used in real.parents or real in used.parents:
                return True
    return False


def _holds_nothing_new(copy: Path, original: Path) -> bool:
    """Whether every file and link in ``copy`` is also in ``original``, unchanged (#2651).

    A copy keeps the file dates, so size and date tell. Some file systems store dates in steps
    of two seconds.
    """
    try:
        for current, names, filenames in os.walk(copy, followlinks=False, onerror=_walk_error):
            rel = Path(current).relative_to(copy)
            for name in (*names, *filenames):
                if current == str(copy) and folderproof.is_own_mark(name):
                    continue
                ours, theirs = Path(current, name), original / rel / name
                mine, other = os.lstat(ours), os.lstat(theirs)
                if stat.S_IFMT(mine.st_mode) != stat.S_IFMT(other.st_mode):
                    return False
                if stat.S_ISLNK(mine.st_mode):
                    if os.readlink(ours) != os.readlink(theirs):
                        return False
                elif stat.S_ISREG(mine.st_mode):
                    if mine.st_size != other.st_size or (
                        abs(mine.st_mtime_ns - other.st_mtime_ns) > 2_000_000_000
                    ):
                        return False
                elif not stat.S_ISDIR(mine.st_mode):
                    return False
    except (OSError, RelocateError):
        return False
    return True


def finish_interrupted_moves(profiles: Mapping[str, Any]) -> list[str]:
    """Recover only with recorded directory identities; ambiguity preserves files and record.

    A rename keeps the source inode. A published copy keeps its recorded partial inode.
    Legacy path-only records cannot prove ownership and are retained for manual recovery.
    """
    notes: list[str] = []
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        record = profile.get(MOVE_IN_PROGRESS)
        if not isinstance(record, Mapping):
            if record is not None:
                profile.pop(MOVE_IN_PROGRESS, None)
            continue
        if process.operation_in_progress(name):
            continue  # another Nadare is still moving it: nothing was interrupted
        src_text, dst_text = record.get("from"), record.get("to")
        if not all(isinstance(t, str) and t.strip() and "\x00" not in t
                   for t in (src_text, dst_text)):
            profile.pop(MOVE_IN_PROGRESS, None)
            continue
        src, dst = Path(os.path.expanduser(src_text)), Path(os.path.expanduser(dst_text))
        source_id = _record_id(record, "source_id")
        if source_id is None or not _anchor_matches(record):
            notes.append(
                f"{name}: Move identity cannot be verified; files and recovery record kept."
            )
            continue
        token = record.get("token")
        present = _identity(src)
        if present == source_id:
            # The game still uses src; this branch forgets the record. The copy, unfinished or
            # finished, goes only on its proof; a finished one also has to match the original.
            partial = dst.with_name(dst.name + PARTIAL_SUFFIX)
            partial_id = _record_id(record, "partial_id")
            if partial_id is not None and folderproof.matches(
                partial, "move", folderproof.record_of(partial_id, token)
            ):
                if not discard_copy(partial, "move", folderproof.record_of(partial_id, token)):
                    # Its marker and this record stay, so the next start tries again (#2674).
                    notes.append(f"{name}: could not remove all of its unfinished copy {partial}")
                    continue
                notes.append(f"{name}: removed its verified unfinished copy at {partial}")
            elif (
                partial_id is None
                and folderproof.valid_token(token)
                and discard_unstarted_partial(partial, "move", token)
            ):
                notes.append(f"{name}: removed the empty folder of an interrupted Move")
            elif os.path.lexists(partial):
                notes.append(f"{name}: unverified folder at {partial} was kept.")
            copy_proof = folderproof.record_of(partial_id, token)
            if (
                folderproof.matches(dst, "move", copy_proof)
                and folderproof.matches(src, "move", folderproof.record_of(source_id, token))
                and not _in_use(profiles, dst)
                and _holds_nothing_new(dst, src)
                and discard_copy(dst, "move", copy_proof)
            ):
                # Stopped after the copy got its final name, before the game was pointed at it.
                notes.append(f"{name}: removed the copy of an interrupted Move at {dst}")
            elif dst.exists():
                notes.append(f"{name}: a copy may be at {dst}; the game still uses {src}.")
            # Always a note: without one the caller does not save, and the record comes back.
            notes.append(f"{name}: cleared the record of an interrupted Move")
            profile.pop(MOVE_IN_PROGRESS, None)
            continue
        copied_id = _record_id(record, "partial_id")
        # The renamed source or the published copy, proven by its marker: a folder that later
        # got the same inode number is not adopted (folderproof).
        if not os.path.lexists(src) and any(
            folderproof.matches(dst, "move", folderproof.record_of(pair, token))
            for pair in (source_id, copied_id) if pair is not None
        ):
            _repoint(profile, src, dst)
            try:
                real_src = src.resolve()
            except OSError:
                real_src = src
            if real_src != src:
                _repoint(profile, real_src, dst)
            profile.pop(MOVE_IN_PROGRESS, None)
            notes.append(f"{name}: finished its verified Move to {dst}")
        else:
            notes.append(
                f"{name}: Move is unresolved; files and recovery record kept "
                "until its drives return."
            )
    return notes
