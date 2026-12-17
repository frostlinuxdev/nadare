# SPDX-License-Identifier: GPL-3.0-or-later
"""Space checks for unattended direct downloads (#2375). All planning runs in the worker."""

from __future__ import annotations

import logging
import zipfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from . import (
    directdl,
    diskspace,
    download,
    endfieldpatch,
    kuropatch,
    lastdiff,
    sophon,
    sophon_ldiff,
)
from .backends import BackendContext, BackendError
from .events import Cancelled, Event

log = logging.getLogger(__name__)
GIB = 2**30
# Measured first-start data (#2405), NIKKE resources and Mongil's published total (#2374).
GAME_DATA = {"silverpalace": 11_235_216_182, "nikke": 23_000_000_000, "mongil": 20_000_000_000}
UNKNOWN = "Required space is unknown."
SHORT = "Not enough free space."


def reserve_bytes(tag: str, install: int) -> int:
    """Keep at least the known game data, or a floor plus 10% for later growth."""
    return max(GAME_DATA.get(tag, 0), 8 * GIB + max(0, install) // 10)


class Guard:
    """Hold a volume reservation for one worker and stop through its normal cancel path."""

    def __init__(self, ctx: BackendContext, root: Path, tag: str, install: int):
        self.ctx = ctx
        self.root = root
        self.reserve = reserve_bytes(tag, install)
        self.emit = ctx.emit
        self.promise = None
        self.stopped = False

    def __enter__(self):
        return self

    def require(self, peak: int | None) -> None:
        if peak is None or peak < 0:
            raise BackendError(UNKNOWN, code=4)
        needed = peak + self.reserve
        if diskspace.free_bytes(self.root) < needed:
            raise BackendError(SHORT, code=4)
        self.promise = diskspace.reserve(self.root, needed, owner=self.ctx.name, margin=0)
        self.ctx.emit = self._progress

    def check_update(self, plan, installed, fetch, **kwargs):
        try:
            peak = update_peak(plan, self.root, self.ctx.cancel, **kwargs)
            info = plan.extra.get(endfieldpatch.EXTRA_KEY)
            if (
                peak is not None
                and isinstance(info, endfieldpatch.PatchInfo)
                and info.from_version == installed
            ):
                work = endfieldpatch.work_folder(info, self.root)
                entries = endfieldpatch._load_list(info, fetch)
                writes = endfieldpatch._write_bytes(self.root, entries)
                peak += endfieldpatch.peak_bytes(info, work, writes)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - no reliable plan, no unattended download
            raise BackendError(UNKNOWN, code=4) from exc
        self.require(peak)

    def _progress(self, event: Event) -> None:
        if event.kind == "progress" and not self.stopped:
            try:
                low = diskspace.free_bytes(self.root) < self.reserve
            except (OSError, BackendError):
                low = True
            if low:
                self.stopped = True
                log.warning("%s: %s", self.ctx.name, SHORT)
                self.ctx.cancel.cancel()
        self.emit(event)

    def __exit__(self, *exc):
        self.ctx.emit = self.emit
        if self.promise is not None:
            self.promise.release()
        if self.stopped:
            raise BackendError(SHORT, code=4)


def _file_bytes(files: Sequence[directdl.RemoteFile], *, cache: bool) -> int | None:
    """Extra packed input, and for a separate cache the entire output and ranged joins."""
    total = 0
    for file in files:
        if file.size is None or file.size < 0:
            return None
        if cache:
            total += file.size + download.join_room(file.url, file.size)
        if file.packed:
            if (file.packed.size or 0) <= 0:
                return None
            total += file.packed.size + download.join_room(file.url, file.packed.size)
    return total


def predownload_peak(plan, root, cache, cancel, files) -> int | None:
    if not plan.sophon:
        if files is None:
            files = directdl.plan_missing(plan, root, cancel=cancel)[0]
        return _file_bytes(files, cache=True)
    chunks = {}
    with closing(download.HttpClientPool()) as pool:
        for pkg in plan.sophon:
            entries = sophon._load_manifest(pool, pkg, cancel)
            chunks.update(sophon._needed_chunks(entries, root, cancel))
    if any(
        not sophon._CHUNK_NAME_RE.fullmatch(name) or chunk.csize <= 0
        for name, chunk in chunks.items()
    ):
        return None
    return sum(
        chunk.csize
        for name, chunk in chunks.items()
        if sophon._read_cached_chunk(cache / name, chunk) is None
    )


def _sophon_peak(plan, root, cancel) -> int:
    # Fresh files stay. Replacements grow in place after one staged copy at a time.
    # Count all possible diffs before the chunk pass, including its whole-file fallback.
    total = 0
    with closing(download.HttpClientPool()) as pool:
        for pkg in plan.sophon:
            entries = sophon._load_manifest(pool, pkg, cancel)
            largest = 0
            for entry in entries:
                target = sophon._target_path(root, entry.path)
                old = target.stat().st_size if target.is_file() else 0
                total += max(0, entry.size - old)
                largest = max(largest, min(old, entry.size))
            installed = sophon._installed_name(sophon._superseded_ledgers(pkg, root))
            source, items = sophon_ldiff.prepare(pool, pkg, installed, root, entries, cancel)
            total += largest + sophon_ldiff.peak_bytes(source, items)
    return total


def _archive_peak(plan, archive, cancel) -> int | None:
    # A failed ranged read can fall back to downloading the entire archive. A compressed
    # length alone (_pack_space_needed's floor) says nothing about its unpacked size.
    parts = archive.parts or (archive.source,)
    if archive.unwrap != ("zip",) or any((p.size or 0) <= 0 for p in parts):
        return None
    unpacked = archive.installed_size
    if not unpacked and archive.stream:
        with (
            directdl._stream_reader(
                parts,
                dict(parts[0].headers),
                cancel,
                pin=archive.pin,
                redirect_allowed=plan.redirect_allowed,
            ) as reader,
            zipfile.ZipFile(reader) as zf,
        ):
            entries = directdl._zip_entries(zf, archive.strip_prefix, archive.dest_prefix)
            unpacked = sum(info.file_size for info, _ in entries)
    if not unpacked or unpacked < 0:
        return None
    packed = _file_bytes(parts, cache=True)
    if packed is None:
        return None
    return packed + unpacked  # multipart ZIPs are read through _JoinedFile


def update_peak(
    plan,
    root,
    cancel,
    *,
    workers,
    patches=None,
    chunk_cache=None,
    trusted=None,
) -> int | None:
    """An upper bound on additional bytes. The old install already reduces free space."""
    # BPSR also derives per-object patches from the old inventory after planning.
    if plan.game_tag == "bpsr" or plan.fallback or lastdiff.rows_of(plan):
        return None
    if not (plan.files or plan.archives or plan.sophon):
        return None
    files, archives = directdl.plan_missing(plan, root, cancel=cancel, trusted=trusted)
    extra = _file_bytes(files, cache=False)
    if extra is None:
        return None
    need = extra + directdl._loose_space_needed(files, root, chunk_cache, workers=workers)
    for archive in archives:
        peak = _archive_peak(plan, archive, cancel)
        if peak is None or peak < 0:
            return None
        need += peak
    if patches is not None:
        staging = 0
        for group in patches.groups:
            patch = _file_bytes([group.patch], cache=True)
            if patch is None:
                return None
            staging = max(
                staging, patch + sum(o.size for o in group.outputs) + kuropatch.SPARE_BYTES
            )
        need = max(need + staging, patches.publisher_disk_bytes)
    if plan.sophon:
        need += _sophon_peak(plan, root, cancel)
    return need
