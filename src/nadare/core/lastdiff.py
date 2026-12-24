# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-object update patches published beside a file list (Tower of Fantasy, NTE, Snowbreak).

The Perfect World patcher publishes two manifests in one zip: ``ResList.bin`` (the install)
and ``lastdiff.bin`` (a ``PatchList`` of the objects that changed between versions). A row
names the md5 and size of an old object, those of the new one, and a patch object kept in the
same content-addressed tree as the objects (``Res/<m>/<md5>.<size>``). Seasun's Snowbreak
manifest gives the same three things for a pak (``base``, ``hash``, ``diff``, ``diffSizeBytes``),
except the size of the old pak, which no row here needs. Every patch is a stock ``HDIFF13``
diff from exactly that old object to that new one (:mod:`hpatch`).

This module is only a speed-up in front of the normal whole-file sync. A row is applied only
when the installed file is exactly the object the row was made from (size where the publisher
gives one, and md5) and the result matches the md5 the file list gives, so a row from another
version, a damaged patch or a wrong guess only costs the attempted patches: the object is then
downloaded whole by the sync that always runs afterwards.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import threading
import xml.etree.ElementTree as ET
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

from . import directdl, diskspace, hpatch
from .backends import BackendError
from .download import regular_file_md5 as _md5_of
from .events import Cancel, Cancelled, Emitter, Event, emitter, patch_finished, patch_step
from .scratch import clear_scratch

log = logging.getLogger(__name__)

#: Key in ``Plan.extra``: the patch rows a ResList's ``lastdiff.bin`` gave for this version.
EXTRA_KEY = "object_patches"
#: Staging folder for the downloaded patch and the file it builds, inside the install's state
#: folder so the last step is a rename and never a copy.
STAGING = "object-patch"
#: Free space kept on top of the patch and the object it builds.
SPARE_BYTES = 512 * 1024 * 1024
#: A patch list is a few hundred rows; anything far bigger is not one Nadare should read.
MAX_XML = 16 * 1024 * 1024
MAX_ROWS = 16_384
MAX_STEPS = 10

_MD5 = re.compile(r"[0-9a-fA-F]{32}")
_ENTITIES = ("<!DOCTYPE", "<!ENTITY")


@dataclass(frozen=True)
class Row:
    """One patch row: the object it was made from, the object it builds, and the patch.

    ``old_size`` is the old object's size when the publisher gives it, else ``None`` (Snowbreak
    names only the base md5): the installed file is then identified by its md5 alone.
    """

    path: str
    new_md5: str
    new_size: int
    old_md5: str
    old_size: int | None
    patch: directdl.RemoteFile


def _object(value: object, name: str) -> tuple[str, int]:
    """``"<md5>.<size>"`` as the patch list writes an object's identity."""
    if not isinstance(value, str) or "." not in value:
        raise ValueError(f"invalid {name}: {value!r}")
    digest, _, size = value.rpartition(".")
    if not _MD5.fullmatch(digest) or not size.isdigit():
        raise ValueError(f"invalid {name}: {value!r}")
    return digest.lower(), int(size)


def parse(xml: str, res_url: str, files: Iterable[directdl.RemoteFile]) -> tuple[Row, ...]:
    """The rows of ``lastdiff.bin`` that lead to an object of this version.

    Follow incoming edges from current objects, ignoring unrelated history. Bound both
    input rows and the result (different paths may share the same old objects).
    Raises :class:`directdl.DirectError` for a list that is not XML, not a ``PatchList``, too
    large, or comes from a root that is not https.
    """
    if urlparse(res_url).scheme != "https":
        raise directdl.DirectError(f"refusing a patch list from a non-https root: {res_url!r}")
    if not isinstance(xml, str) or len(xml) > MAX_XML:
        raise directdl.DirectError("the patch list is too large or not text")
    if any(head in xml for head in _ENTITIES):
        raise directdl.DirectError("refusing a patch list with entity declarations")
    try:
        root = ET.fromstring(xml.encode("utf-8"))
    except (ET.ParseError, ValueError, TypeError) as exc:
        raise directdl.DirectError("the patch list is not valid XML") from exc
    if root.tag != "PatchList":
        raise directdl.DirectError(f"not a PatchList: {root.tag!r}")

    base = res_url.rstrip("/")
    incoming: dict[tuple[str, int], list[Row]] = {}
    if len(root) > MAX_ROWS:
        raise directdl.DirectError("too many patch list rows")
    for element in root:
        if element.tag != "Patch":
            continue  # <Section resversion="...">: an optional tag list, no rows to read
        try:
            old_md5, old_size = _object(element.get("oldfile"), "oldfile")
            new_md5, new_size = _object(element.get("newfile"), "newfile")
            patch_md5, patch_size = _object(element.get("patch"), "patch")
            if patch_size <= 0:
                raise ValueError("the patch object is empty")
        except ValueError as exc:
            log.info("patch list: skipping a row Nadare cannot read (%s): %r", exc, element.attrib)
            continue
        incoming.setdefault((new_md5, new_size), []).append(
            Row(
                path="",
                new_md5=new_md5,
                new_size=new_size,
                old_md5=old_md5,
                old_size=old_size,
                patch=directdl.RemoteFile(
                    path=f"Res/{patch_md5[0]}/{patch_md5}.{patch_size}",
                    url=f"{base}/Res/{patch_md5[0]}/{patch_md5}.{patch_size}",
                    size=patch_size,
                    md5=patch_md5,
                ),
            )
        )
    rows: list[Row] = []
    for target in files:
        frontier = [(target.md5, target.size)]
        seen = set()
        for _ in range(MAX_STEPS):
            following = []
            for key in frontier:
                if key in seen:
                    continue
                seen.add(key)
                for row in incoming.get(key, ()):
                    if len(rows) >= MAX_ROWS:
                        raise directdl.DirectError("too many patch routes")
                    rows.append(replace(row, path=target.path))
                    following.append((row.old_md5, row.old_size))
            if not following:
                break
            frontier = following
    return tuple(rows)


def route(
    rows: Iterable[Row],
    digest: str,
    size: int,
    target: directdl.RemoteFile,
    cached: Collection[str] = (),
) -> tuple[Row, ...]:
    """Cheapest route from verified bytes. An empty route leaves the whole file to sync.

    ``cached`` holds the md5 of patches fetched ahead: they cost next to nothing.
    """
    if not target.size or not target.md5:
        return ()
    start = (digest, size)
    goal = (target.md5, target.size)
    outgoing: dict[tuple[str, int], list[Row]] = {}
    for row in rows:
        # A digest-only base can only start a route. Snowbreak has no sized
        # continuations. BPSR supplies sizes after the first recorded digest.
        if row.old_size is None:
            if row.old_md5 != digest:
                continue
            key = start
        else:
            key = (row.old_md5, row.old_size)
        outgoing.setdefault(key, []).append(row)

    # Advance one hop per round. At equal or lower depth only a cheaper path to the
    # same bytes can improve any continuation. Positive costs also rule out cycles.
    best = {start: 0}
    frontier = {start: (0, ())}
    result = ()
    for _ in range(MAX_STEPS):
        following = {}
        for key, (paid, steps) in frontier.items():
            for row in outgoing.get(key, ()):
                if not row.patch.size or row.patch.size < 0:
                    continue
                cost = paid + (1 if row.patch.md5 in cached else row.patch.size)
                dest = (row.new_md5, row.new_size)
                if cost >= min(best.get(dest, target.size), best.get(goal, target.size)):
                    continue
                best[dest] = cost
                if dest == goal:
                    result = (*steps, row)
                else:
                    following[dest] = (cost, (*steps, row))
        if not following:
            break
        frontier = following
    return result


@dataclass
class Outcome:
    applied: int = 0
    skipped: int = 0
    current: int = 0
    saved_bytes: int = 0
    downloaded_bytes: int = 0
    notes: list[str] = field(default_factory=list)


def rows_of(plan: directdl.Plan) -> tuple[Row, ...]:
    """The patch rows a plan carries (empty for a plan whose list had none)."""
    info = plan.extra.get(EXTRA_KEY) if isinstance(plan.extra, Mapping) else None
    return tuple(row for row in info or () if isinstance(row, Row))


def apply(
    plan: directdl.Plan,
    root: Path | str,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    changed: threading.Event | None = None,
    cache: Path | None = None,
) -> Outcome:
    """Patch every object whose installed file is the one its row was made from.

    Everything else is left to the whole-file sync: a missing file, a file of another
    version, not enough free space, a patch that fails its own md5 or builds other bytes than
    the ResList promises. A cancellation is not a patch problem and is raised. Patches in
    ``cache`` (a predownload, :func:`ahead`) are used before the network.
    """
    say = emitter(emit)
    root = Path(root)
    outcome = Outcome()
    grouped: dict[str, list[Row]] = {}
    for row in rows_of(plan):
        grouped.setdefault(row.path, []).append(row)
    if not grouped:
        return outcome
    current = {rf.path: rf for rf in plan.files}
    directdl._check_work_dirs(root)  # never clear a staging folder through a linked .nadare (#2232)
    staging = root / directdl.STATE_DIR / STAGING
    clear_scratch(staging)
    total = len(grouped)
    # A link or an uncleared directory must never become the parent of a work folder.
    try:
        staging.mkdir(mode=0o700, parents=True)
    except OSError:
        outcome.skipped = total
        outcome.notes.append("cannot create a clean patch folder")
        return outcome
    try:
        for number, (path, rows) in enumerate(grouped.items(), 1):
            if cancel is not None:
                cancel.raise_if_cancelled()
            target_file = current.get(path)
            if target_file is None:
                continue  # a path this version no longer installs
            progress = patch_step(say, number, total) if total > 1 else say
            reason = _apply_one(
                target_file,
                rows,
                root,
                staging,
                number=number,
                single_object=total == 1,
                emit=progress,
                cancel=cancel,
                changed=changed,
                plan=plan,
                outcome=outcome,
                cache=cache,
            )
            patch_finished(say, number, total)
            if reason:
                outcome.skipped += 1
                outcome.notes.append(f"{path}: {reason}")
                log.info("object patch %s skipped: %s", path, reason)
    finally:
        clear_scratch(staging)
    return outcome


def _cached_patches(rows: Iterable[Row], cache: Path | None) -> frozenset[str]:
    """The md5 of every row's patch that ``cache`` holds as a plain file."""
    if cache is None:
        return frozenset()
    return frozenset(
        str(row.patch.md5) for row in rows if directdl._cached_regular(cache, row.patch) is not None
    )


def _take_cached(
    patch: directdl.RemoteFile, target: Path, cache: Path | None, cancel: Cancel | None
) -> bool:
    """Copy a patch fetched ahead to ``target``; False when it is absent or damaged.

    A copy: the same patch can serve a second path, and the cache goes with the update.
    """
    found = directdl._cached_regular(cache, patch) if cache is not None else None
    if found is None or not directdl._verify_remote(found, patch, cancel=cancel):
        return False
    try:
        shutil.copyfile(found, target)
    except OSError:
        target.unlink(missing_ok=True)
        return False
    return True


def ahead(
    plan: directdl.Plan, root: Path | str, *, cancel: Cancel | None = None
) -> list[directdl.RemoteFile]:
    """What a predownload of ``plan`` fetches: patches where they fit, else whole objects.

    The installed files are only read. The paks' entries are not fetched ahead.
    """
    root = Path(root)
    by_path: dict[str, list[Row]] = {}
    for row in rows_of(plan):
        by_path.setdefault(row.path, []).append(row)
    wanted: dict[str, directdl.RemoteFile] = {}
    for rf in directdl.plan_missing(plan, root, cancel=cancel)[0]:
        steps: tuple[Row, ...] = ()
        rows = by_path.get(rf.path)
        if rows:
            try:
                target = directdl._safe_destination_path(root, rf.path, directory=False)
                info = target.lstat()
                if stat.S_ISREG(info.st_mode):
                    steps = route(rows, _md5_of(target, cancel), info.st_size, rf)
            except (OSError, directdl.DirectError):
                steps = ()  # absent or unreadable: the update downloads it whole
        for item in [row.patch for row in steps] or [rf]:
            wanted.setdefault(str(item.md5), item)
    return list(wanted.values())


def _apply_one(
    target_file: directdl.RemoteFile,
    rows: list[Row],
    root: Path,
    staging: Path,
    *,
    number: int,
    single_object: bool,
    emit: Emitter,
    cancel: Cancel | None,
    changed: threading.Event | None,
    plan: directdl.Plan,
    outcome: Outcome,
    cache: Path | None,
) -> str:
    """Apply one object's route; return why it was skipped, or ``""`` when it was applied."""
    try:
        target = directdl._safe_destination_path(root, target_file.path, directory=False)
        info = target.lstat()
    except FileNotFoundError:
        return "the installed file is missing"
    except (OSError, directdl.DirectError) as exc:
        return str(exc) or exc.__class__.__name__
    if not stat.S_ISREG(info.st_mode):
        return "the installed file is not a plain file"
    digest = None
    if info.st_size == target_file.size or any(
        row.old_size is None or row.old_size == info.st_size for row in rows
    ):
        try:
            digest = _md5_of(target, cancel)
        except OSError as exc:
            return f"cannot check the installed file: {exc}"
    if digest is not None and info.st_size == target_file.size and digest == target_file.md5:
        outcome.current += 1
        return "already up to date"
    if cache is not None and directdl._cached_regular(cache, target_file) is not None:
        return "the whole file was downloaded ahead"
    ready = _cached_patches(rows, cache)
    steps = route(rows, digest, info.st_size, target_file, ready) if digest else ()
    if not steps:
        return "the installed file is not the version needed for a smaller patch"
    # Each hop keeps its input, the patch and its output until verification. The original
    # file already occupies space and does not count against free bytes.
    peak = previous = 0
    for row in steps:
        peak = max(peak, previous + row.patch.size + row.new_size)
        previous = row.new_size
    try:
        if diskspace.free_bytes(root) < peak + SPARE_BYTES:
            return "not enough free space to patch beside the old file"
    except Exception as exc:  # noqa: BLE001 - no free-space figure means no patch
        return f"cannot check the free space: {exc}"

    work = staging / str(number)
    try:
        work.mkdir()
        source = target
        downloaded = 0
        for index, row in enumerate(steps):
            # When a single file is changing, count its verified hops instead.
            progress = patch_step(emit, index + 1, len(steps)) if single_object else emit
            patch_file = work / "object.hdiff"
            if not _take_cached(row.patch, patch_file, cache, cancel):
                directdl._download_remote(
                    row.patch,
                    patch_file,
                    emit=progress,
                    cancel=cancel,
                    redirect_allowed=plan.redirect_allowed,
                )
                outcome.downloaded_bytes += row.patch.size
                downloaded += row.patch.size
            built = hpatch.apply(
                source,
                patch_file,
                work / f"output-{index}",
                new_md5=row.new_md5,
                expected_new_size=row.new_size,
                cancel=cancel,
            )
            if cancel is not None:
                cancel.raise_if_cancelled()
            patch_file.unlink()
            if source != target:
                source.unlink()
            source = built
            if single_object:
                patch_finished(emit, index + 1, len(steps))
        directdl._safe_destination_path(root, target_file.path, directory=False)
        os.replace(source, target)
        if changed is not None:
            changed.set()
        outcome.applied += 1
        outcome.saved_bytes += target_file.size - downloaded
    except Cancelled:
        raise
    except (hpatch.HPatchError, directdl.DirectError, BackendError, OSError) as exc:
        return str(exc) or exc.__class__.__name__
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return ""


def update(
    plan: directdl.Plan,
    root: Path | str,
    name: str,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    changed: threading.Event | None = None,
    cache: Path | None = None,
) -> int:
    """Apply the plan's rows, say what happened, and return the patch bytes downloaded."""
    outcome = apply(plan, root, emit=emit, cancel=cancel, changed=changed, cache=cache)
    # A file that already is this version's was looked at and left alone, not downloaded.
    attempted = outcome.applied + outcome.skipped - outcome.current
    if attempted:
        emitter(emit)(
            Event(
                "log",
                f"{name}: patched {outcome.applied} of {attempted} changed file(s); "
                "the rest download in full",
            )
        )
    return outcome.downloaded_bytes


__all__ = [
    "EXTRA_KEY",
    "Outcome",
    "Row",
    "STAGING",
    "ahead",
    "apply",
    "parse",
    "route",
    "rows_of",
    "update",
]
