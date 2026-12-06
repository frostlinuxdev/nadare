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
version, a damaged patch or a wrong guess only costs one patch download: the object is then
downloaded whole by the sync that always runs afterwards.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from . import directdl, diskspace, hpatch
from .events import Cancel, Cancelled, Emitter, Event, emitter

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

_MD5 = re.compile(r"[0-9a-f]{32}")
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
    return digest, int(size)


def parse(xml: str, res_url: str, files: Iterable[directdl.RemoteFile]) -> tuple[Row, ...]:
    """The rows of ``lastdiff.bin`` that lead to an object of this version.

    A row whose new object this file list does not have belongs to another hop and is left
    out, and a row Nadare cannot read is skipped: both only mean that object downloads whole.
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

    objects: dict[str, directdl.RemoteFile] = {}
    for remote in files:
        if remote.md5:
            objects.setdefault(remote.md5.lower(), remote)
    base = res_url.rstrip("/")
    rows: list[Row] = []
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
        target = objects.get(new_md5)
        if target is None or target.size != new_size:
            continue  # this row builds an object of another version
        rows.append(
            Row(
                path=target.path,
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
    return tuple(rows)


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


def _md5_of(path: Path, cancel: Cancel | None) -> str | None:
    """md5 of a regular file (no link followed), or ``None`` when it is not one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        digest = hashlib.md5()  # noqa: S324 - the publisher's own object hash, not a signature
        while block := handle.read(hpatch.BLOCK):
            if cancel is not None:
                cancel.raise_if_cancelled()
            digest.update(block)
    return digest.hexdigest()


def apply(
    plan: directdl.Plan,
    root: Path | str,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    changed: threading.Event | None = None,
) -> Outcome:
    """Patch every object whose installed file is the one its row was made from.

    Everything else is left to the whole-file sync: a missing file, a file of another
    version, not enough free space, a patch that fails its own md5 or builds other bytes than
    the ResList promises. A cancellation is not a patch problem and is raised.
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
    shutil.rmtree(staging, ignore_errors=True)
    total = len(grouped)
    try:
        for number, (path, rows) in enumerate(grouped.items(), 1):
            if cancel is not None:
                cancel.raise_if_cancelled()
            target_file = current.get(path)
            if target_file is None:
                continue  # a path this version no longer installs
            reason = _apply_one(
                target_file, rows, root, staging,
                number=number, total=total, say=say, emit=emit, cancel=cancel,
                changed=changed, plan=plan, outcome=outcome,
            )
            if reason:
                outcome.skipped += 1
                outcome.notes.append(f"{path}: {reason}")
                log.info("object patch %s skipped: %s", path, reason)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return outcome


def _apply_one(
    target_file: directdl.RemoteFile,
    rows: list[Row],
    root: Path,
    staging: Path,
    *,
    number: int,
    total: int,
    say: Emitter,
    emit: Emitter | None,
    cancel: Cancel | None,
    changed: threading.Event | None,
    plan: directdl.Plan,
    outcome: Outcome,
) -> str:
    """Apply one object's row; return why it was skipped, or ``""`` when it was applied."""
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
        digest = _md5_of(target, cancel)
    if digest is not None and info.st_size == target_file.size and digest == target_file.md5:
        outcome.current += 1
        return "already up to date"
    row = next(
        (
            row
            for row in rows
            if row.old_md5 == digest
            and (row.old_size is None or row.old_size == info.st_size)
        ),
        None,
    )
    if row is None:
        return "the installed file is not the version this patch was made for"
    # The old file stays until the new one is complete and checked, so both are on disk.
    try:
        if diskspace.free_bytes(root) < row.patch.size + target_file.size + SPARE_BYTES:
            return "not enough free space to patch beside the old file"
    except Exception as exc:  # noqa: BLE001 - no free-space figure means no patch
        return f"cannot check the free space: {exc}"

    work = staging / str(number)
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(parents=True)
        say(Event("step", f"Applying update patch {number} of {total}"))
        patch_file = work / "object.hdiff"
        directdl._download_remote(
            row.patch,
            patch_file,
            emit=emit,
            cancel=cancel,
            redirect_allowed=plan.redirect_allowed,
        )
        outcome.downloaded_bytes += int(row.patch.size or 0)
        # hpatch checks the old file's size and the new file's md5 before it renames anything.
        built = hpatch.apply(
            target, patch_file, work / "new-object", new_md5=target_file.md5, cancel=cancel
        )
        os.replace(built, target)
        if changed is not None:
            changed.set()
        outcome.applied += 1
        outcome.saved_bytes += max(0, target_file.size - int(row.patch.size or 0))
    except Cancelled:
        raise
    except (hpatch.HPatchError, directdl.DirectError, OSError) as exc:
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
) -> int:
    """Apply the plan's rows, say what happened, and return the patch bytes downloaded."""
    outcome = apply(plan, root, emit=emit, cancel=cancel, changed=changed)
    attempted = outcome.applied + outcome.skipped
    if attempted:
        emitter(emit)(
            Event(
                "log",
                f"{name}: patched {outcome.applied} of {attempted} changed file(s); "
                "the rest download in full",
            )
        )
    return outcome.downloaded_bytes


__all__ = ["EXTRA_KEY", "Outcome", "Row", "STAGING", "apply", "parse", "rows_of", "update"]
