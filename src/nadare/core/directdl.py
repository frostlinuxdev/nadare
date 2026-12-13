# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct game downloads from a publisher's public patch API.

Where :mod:`nadare.core.yostar` consumes a CI-signed Yostar manifest, this module
installs games whose publisher exposes a plain, unauthenticated version/manifest
endpoint. A per-game *source* (``nadare.core.sources.<game>``) turns that
endpoint into a :class:`Plan`; :func:`sync` installs the plan.

A plan has two parts:

``files``
    individual files, each with a URL and an md5, crc32 or sha256 (or none).
    A file may come compressed (:class:`Packed`, gzip): it is unpacked next to its target and
    checked against the file's own size and hash before it replaces anything.
``archives``
    a game shipped as one zip, as a zip containing a zip, or as a zip split into
    ordered parts. They are downloaded into ``<dest>/.nadare-dl``, verified,
    unwrapped into ``dest`` and then deleted.

Nothing is written outside ``dest``; every path is relative and traversal-free.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import http.client
import io
import json
import logging
import lzma
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed
from concurrent.futures import CancelledError as FutureCancelled
from concurrent.futures import wait as wait_futures
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import (
    archivepins,
    atomicfile,
    crc64,
    directslices,
    diskspace,
    hdiffsf,
    installlock,
    paths,
    sevenz,
    sophon,
    xdelta,
)
from . import download as download_module
from .download import DownloadError, download, remote_size
from .events import Cancel, Cancelled, Emitter, Event, emitter
from .gameversion import versions_equal
from .rangefile import BlockMismatch, RangeError, RangePart, RangeReader

if TYPE_CHECKING:
    from .archivepins import ArchivePin, PinPart

log = logging.getLogger(__name__)

#: Cache directory (under the install dir) for in-flight archive downloads.
#: Most files fetched in parallel. A game with tens of thousands of small files is latency-bound
#: per connection, so one install needs well over 16 connections to fill a fast line.
MAX_WORKERS = 64
#: Most packs on disk in ``.nadare-dl`` at once: pack N unpacks while pack N+1 downloads (#1817).
_MAX_INFLIGHT_PACKS = 2
_PLAN_CHECK_MAX_WORKERS = 16
#: Fewest seconds between two "checked N of M files" reports (#831: ~47,000 files took a
#: minute with nothing on screen). Each report is a logged step line, so not too often.
_CHECK_PROGRESS_INTERVAL = 2.0
DL_DIR = ".nadare-dl"
#: Directory (under the install dir) holding one ``<name>.done`` per unwrapped archive.
STATE_DIR = ".nadare"
#: Subfolder of :data:`STATE_DIR` holding the archive a patched update starts from (#2116).
KEEP_DIR = "keep"

#: Block size for the Range reader used by streamed zip installs. Smaller than the
#: reader's default so an update only fetches the blocks around changed members.
_STREAM_BLOCK = 64 << 10
#: Sequential member reads fetch 4 MB per request; random access still fetches one
#: 64 KB block.
_STREAM_READAHEAD = 4 << 20
#: Most solid blocks of a streamed 7z decoded at once. Each worker holds a decoder (tens of MB of
#: LZMA dictionary) and a connection; 8 is enough to fill a fast line on one machine.
_MAX_7Z_WORKERS = 8
#: Size of the chunks copied out of a zip member (and counted for progress).
_STREAM_CHUNK = 1 << 20
#: Largest gap between adjacent wanted slices coalesced into one Range GET (#2120).
#: Covers per-entry container headers (~150-250 B in Perfect World <Pak>) without pulling big gaps.
_SLICE_COALESCE_GAP = 4 << 10
#: Largest coalesced multi-member Range span for streamed slices (#2120).
_SLICE_MAX_SPAN = 8 << 20
#: Most parallel Range connections for one streamed slices pack (#2120).
_MAX_SLICE_WORKERS = 4
#: Retries per ranged slice span on transient HTTP or transport errors.
_SLICE_RETRIES = 2
_SLICE_BACKOFF = 0.25
#: Range-fetch a slices pack only when the span bytes to fetch are strictly below this share of
#: the whole pack (#1969). Above it, one whole GET avoids extra round-trips and verifies the
#: container's own checksum directly.
_SLICE_RANGE_MAX_PERCENT = 95
#: Codecs a :class:`Packed` file may come in (#1557: CZN's dpms chunks are gzip).
PACKED_CODECS = frozenset({"gzip"})
#: Suffix of a packed file's compressed copy next to its target (its resumable download is
#: ``<target>.nadare-gz.part``). Only Nadare uses the name, so a finished sync removes leftovers.
PACKED_SUFFIX = ".nadare-gz"
#: Most bytes a packed file may unpack to when the plan declares no size (a bomb guard).
MAX_UNPACKED_BYTES = 8 << 30


class DirectError(RuntimeError):
    """The plan is invalid, a download failed, or a hash/size did not match.

    Its text reaches the run log and the error dialog, so every URL in it is cut to
    scheme, host and path (no query string, fragment or userinfo).
    """

    def __init__(self, *args: object) -> None:
        args = tuple(
            download_module.public_text(a) if isinstance(a, str) else a for a in args
        )
        super().__init__(*args)


class InstallPathError(DirectError):
    """The install folder is in the way (a folder where a file goes, a symlink in the path).

    Nothing is wrong with the archive, so the verified copy in the cache is kept for the
    next try (audit 11-30, #2011).
    """


class InstallBusy(DirectError):
    """Another install or update already syncs this folder; nothing was touched."""


@dataclass(frozen=True)
class Packed:
    """The server sends a file compressed (#1557).

    The bytes at ``RemoteFile.url`` are the file compressed with ``codec``; ``size``, ``md5`` and
    ``sha256`` describe those compressed bytes (``None``: not declared). The ``RemoteFile``'s own
    ``size`` and hashes stay the unpacked file's, so every check of an installed tree is the same
    as for a plain file.
    """

    codec: str = "gzip"
    size: int | None = None
    md5: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class FileChunk:
    """One verified byte range of a :class:`RemoteFile` (inclusive ``start``..``end``, #2117)."""

    start: int
    end: int
    md5: str


@dataclass(frozen=True)
class RemoteFile:
    """One downloadable object.

    ``path`` is relative to the install dir (for a plain file) or a cache file
    name (for an archive part). ``md5``/``sha256`` are lowercase-insensitive hex,
    ``crc32`` is 8 hex digits. ``headers`` are sent with the request (e.g. Referer).
    ``crc64`` is the whole-file CRC-64/XZ Yostar's manifests list (#1452); ``None`` means
    not declared (0 is a real value: the empty file's). ``packed``: the server sends the file
    compressed (see :class:`Packed`). ``mirrors``: alternate full URLs for the same object,
    tried in order when ``url`` fails with a host/transport error (#2118). ``chunks``:
    optional contiguous byte-range checksums for per-chunk Range repair (#2117).
    """

    path: str
    url: str
    size: int | None = None
    md5: str | None = None
    sha256: str | None = None
    crc32: str | None = None
    headers: tuple[tuple[str, str], ...] = ()
    crc64: int | None = None
    packed: Packed | None = None
    mirrors: tuple[str, ...] = ()
    chunks: tuple[FileChunk, ...] = ()


@dataclass(frozen=True)
class Member:
    """A file stored as a byte range inside a downloaded pack (``unwrap=("slices",)``)."""

    path: str
    offset: int
    size: int
    md5: str | None = None
    crc32: str | None = None


@dataclass(frozen=True)
class PatchChain:
    """Publisher patches applied in order to an archive Nadare kept (#2116).

    ``base`` is the kept archive, relative to the install dir and inside :data:`STATE_DIR`;
    ``base_crc32`` is its CRC-32 as the publisher lists it. ``outputs`` holds the CRC-32 the
    publisher lists for each patch's result, in order, so every hop is checked before its
    result is used as the next one's input.
    """

    base: str
    base_crc32: str
    outputs: tuple[str, ...]


@dataclass(frozen=True)
class Archive:
    """A game shipped as an archive.

    ``source`` is the downloaded object (or, when ``parts`` is non-empty, the
    *concatenation* of ``parts`` in order, verified against ``source``'s hashes).
    ``unwrap`` is ``("zip",)``, ``("7z",)``, ``("slices",)``, ``("zip", "zip")``, or
    ``("xdelta",)`` followed by one of those: then ``parts`` are publisher patches applied to
    :attr:`chain`'s kept archive, and what is unpacked is the result (#2116). With
    ``("zip", "zip")`` the outer zip must contain exactly one file, which is itself
    a zip extracted into ``dest``; ``inner_crc32`` (if set) is checked against that
    one inner file before the second extraction.
    """

    name: str
    source: RemoteFile
    parts: tuple[RemoteFile, ...] = ()
    unwrap: tuple[str, ...] = ("zip",)
    inner_crc32: str | None = None
    #: With ``unwrap == ("slices",)``: the files to cut out of the downloaded pack
    #: (``source``, or the joined ``parts``), each ``pack[offset : offset + size]``.
    members: tuple[Member, ...] = ()
    #: With ``unwrap`` in ``("zip",)``, ``("7z",)`` or ``("slices",)``: read only the
    #: needed byte ranges straight off the server instead of downloading the whole
    #: container first. Members are checked by their own manifest/archive checksums
    #: (the declared whole-archive hash is not read), files that already match are
    #: skipped, and any Range failure falls back to the whole download (#2120).
    stream: bool = False
    #: Published per-block checksums for a streamed install, when the index has one.
    pin: ArchivePin | None = None
    #: The role this archive plays across versions ("client"), for a publisher that renames the
    #: archive every version (Aether Gazer, Brown Dust 2): a record with the same slot and
    #: another name is an earlier version of it, so its dropped files are pruned (#967).
    slot: str = ""
    #: An incremental archive adds to its slot instead of replacing earlier receipts.
    #: A later full archive in the same slot can still supersede it.
    additive: bool = False
    #: Leading folder stripped from every zip member (e.g. ``"game_mini/"``); members outside
    #: it are refused.
    strip_prefix: str = ""
    #: Leading folder prepended to every zip member (e.g. ``"Data/AssetBundles_Windows/"``),
    #: so extracted files land under it and are recorded with their install-root-relative
    #: paths (#2125).
    dest_prefix: str = ""
    #: The bytes the archive unpacks to, when the publisher says (0: read from the archive).
    installed_size: int = 0
    #: With ``unwrap[0] == "xdelta"``: the kept archive to patch and what each hop must
    #: produce (#2116). ``None`` for every other archive.
    chain: PatchChain | None = None
    #: Where to keep this archive's file after it unpacked, so a later version can be patched
    #: from it: relative to the install dir, inside :data:`STATE_DIR` (#2116). ``""``: the
    #: archive is deleted after unpacking, as every other one is.
    keep_as: str = ""


#: ``Plan.extra`` flag: an update from any installed version downloads the whole plan again
#: (no delta Nadare can apply yet, e.g. Endfield #1936), so the plan's download total is
#: what the update downloads (#1966).
FULL_UPDATE_KEY = "update_is_full_download"


@dataclass(frozen=True)
class Plan:
    game_tag: str
    version: str
    files: tuple[RemoteFile, ...] = ()
    archives: tuple[Archive, ...] = ()
    #: Relative path of the game executable the install should produce.
    exe: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: HoYo-style chunked packages, installed after the files and archives.
    sophon: tuple[sophon.SophonPackage, ...] = ()
    #: Per-hop redirect allow-list for every download of this plan's files and archives
    #: (Yostar keeps downloads on its own hosts, #1452). ``None``: redirects as
    #: :mod:`download` allows them. Not part of equality: two plans that install the same
    #: files are the same plan. Streamed archives apply it to every ranged read (#1798). A plan
    #: with a guard and Sophon packages is refused, because that path cannot apply it.
    redirect_allowed: Callable[[str], bool] | None = field(default=None, compare=False)
    #: Loose-file games (#1825): keep a ledger of :attr:`files` (path, size, md5) and, after a
    #: successful sync, remove a file the previous ledger listed that this plan no longer does
    #: (through the same guards as archive members). Off for plans whose file list is partial.
    prune_files: bool = False
    #: Relative paths to delete after the archives are installed: a delta's delete list
    #: (Mongil, #1970). Each goes through the install path guard; a folder or a link is left
    #: alone, and a path that is already gone is skipped.
    remove_paths: tuple[str, ...] = ()
    #: The plan to sync instead when this one fails: a delta falls back to the publisher's
    #: whole package (#1970). Cancellation never uses it.
    fallback: Plan | None = field(default=None, compare=False)
    #: Optional post-sync hook called with ``(plan, root, installed_paths, log_line)`` after a
    #: successful sync when every package's owned files are known (#1971). Must never fail
    #: the install.
    post_sync: Callable[[Plan, Path, frozenset[str], Callable[[str], None]], None] | None = field(
        default=None, compare=False
    )
    #: Sophon packages a finished sync removes: a pattern fullmatched against the names of the
    #: installed receipts not in :attr:`sophon` (HoYo voice languages the profile dropped,
    #: #1946). Files another package owns are kept. ``""`` removes nothing.
    retire_sophon: str = field(default="", compare=False)
    #: Relative paths the publisher's list names but the game now manages itself (Silver
    #: Palace's own patches, #2405): left out of :attr:`files`, so never fetched or checked,
    #: and never pruned although an earlier ledger lists them.
    keep_paths: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PlanSize:
    """What a plan moves over the network and what it leaves on disk (#1967).

    Both are floors: an archive the plan does not describe the inside of counts as its own
    download size, since its unpacked size is only known once the archive is read.
    """

    download: int
    install: int


def plan_size(plan: Plan) -> PlanSize:
    """The plan's own size figures, from the plan alone (no network, no disk)."""
    download = 0
    install = 0
    for rf in plan.files:
        download += int(_transfer_size(rf) or 0)
        install += int(rf.size or 0)
    for archive in plan.archives:
        sliced = _slices_planned_bytes(archive)
        if sliced is not None:
            arc_dl, arc_inst = sliced
            download += arc_dl
            install += arc_inst
        else:
            size = _archive_size(archive)
            download += size
            install += int(archive.installed_size or 0) or size
    for package in plan.sophon:
        download += int(getattr(package, "compressed_size", 0) or 0)
        install += int(package.size or 0)
    return PlanSize(download=download, install=install)


def plan_install_is_floor(plan: Plan) -> bool:
    """True when :func:`plan_size`'s install figure is a floor: an archive that does not state
    its unpacked size counts as its download size (Strinova's 7z packs, #2374)."""
    return any(
        _slices_planned_bytes(archive) is None and not archive.installed_size
        for archive in plan.archives
    )


class SyncSummary(dict):
    """What :func:`sync` returns: ``{"downloaded": n, "skipped": m}``, plus ``fetched_bytes``.

    ``fetched_bytes`` (an attribute, so the dict compares as before) is what came over the
    network: loose files and packs fetched now, files taken from the predownload left out (#1830).
    """

    def __init__(self, *, downloaded: int, skipped: int, fetched_bytes: int) -> None:
        super().__init__(downloaded=downloaded, skipped=skipped)
        self.fetched_bytes = fetched_bytes


class _OverallProgress:
    """One overall ``done / total`` for a batch of loose files downloaded in parallel (#780).

    Every worker reports its own file's counter, so the raw events jump between 156 MB, 7 KB and
    5 KB totals. This sums them, never goes backwards, and emits at most every ``INTERVAL`` s.
    """

    INTERVAL = 0.25
    #: Seconds without new bytes before the same figure is said again: a speed measured over a
    #: window then falls to zero during a stall instead of keeping its last value (#2281).
    STALL_REPEAT = 1.0

    def __init__(self, files: Sequence[RemoteFile], emit: Emitter | None) -> None:
        self._say = emitter(emit)
        self._lock = threading.Lock()
        self._file_total = {rf.path: int(_transfer_size(rf) or 0) for rf in files}
        self._file_done = dict.fromkeys(self._file_total, 0)
        self._total = sum(self._file_total.values())
        self._done = 0
        self._cached = 0
        self._resumed = 0
        self._last = float("-inf")

    def count_parts(self, files: Sequence[RemoteFile], root: Path) -> None:
        """Count what each file's ``.part`` already holds, before any worker starts (#2281).

        A resume then shows its real share at once, and those bytes are not fetched again."""
        with self._lock:
            for rf in files:
                have = min(_part_bytes(rf, root), self._file_total[rf.path])
                if have > self._file_done[rf.path]:
                    self._done += have - self._file_done[rf.path]
                    self._resumed += have - self._file_done[rf.path]
                    self._file_done[rf.path] = have
            if self._resumed:
                self._last = time.monotonic()
                self._publish()

    @contextlib.contextmanager
    def repeating(self) -> Iterator[None]:
        """While open, say the same figure again after :attr:`STALL_REPEAT` s without bytes."""
        stop = threading.Event()
        measurement = download_module.current_transfer()

        def run() -> None:
            download_module.inherit_transfer(measurement)  # the connection count stays right
            while not stop.wait(self.STALL_REPEAT):
                with self._lock:
                    now = time.monotonic()
                    if now - self._last >= self.STALL_REPEAT:
                        self._last = now
                        self._publish()

        thread = threading.Thread(target=run, name="nadare-progress-repeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def sink(self, rf: RemoteFile) -> Emitter:
        """The emitter one file's download reports to: progress is summed, the rest passes on."""

        def forward(event: Event) -> None:
            data = event.data if isinstance(event.data, dict) else {}
            if event.kind == "progress" and data.get("stage") == "download":
                self._update(rf.path, int(data.get("done") or 0), int(data.get("total") or 0))
            else:
                if event.kind == "log":
                    kept = data.get("chunk_repair_kept")
                    if isinstance(kept, int) and not isinstance(kept, bool) and kept > 0:
                        with self._lock:
                            self._cached += kept
                self._say(event)

        return forward

    def finished(self, rf: RemoteFile) -> None:
        """A file that needed no download (or just ended) counts as complete."""
        self._update(rf.path, self._file_total[rf.path], self._file_total[rf.path])

    def from_cache(self, rf: RemoteFile) -> None:
        """A file the predownload already had: complete, but not fetched now (#1830)."""
        with self._lock:
            self._cached += self._file_total[rf.path] - self._file_done[rf.path]
        self.finished(rf)

    @property
    def fetched(self) -> int:
        """Bytes that came over the network in this sync, cache hits left out."""
        with self._lock:
            return max(0, self._done - self._cached - self._resumed)

    def _update(self, path: str, done: int, total: int) -> None:
        with self._lock:
            if total > self._file_total[path]:
                self._total += total - self._file_total[path]
                self._file_total[path] = total
            if done > self._file_done[path]:
                self._done += done - self._file_done[path]
                self._file_done[path] = done
            now = time.monotonic()
            if now - self._last >= self.INTERVAL:
                self._last = now
                self._publish()

    def _publish(self) -> None:
        if self._total > 0:
            download_module._emit_progress(self._say, "download", self._done, self._total)

    def flush(self) -> None:
        """Say where things stand now, whatever the throttle."""
        with self._lock:
            self._publish()


class _PackProgress:
    """One overall ``done / total`` across packs, including overlapping downloads.

    Each pack's download reports its own ``done / total``, so with 20 packs (Reverse: 1999,
    31 GiB) the bar filled and said "less than a minute left" 20 times. Each pack's bytes are
    tracked independently and summed out of all packs' planned bytes, so overlapping pack N and
    pack N+1 both move the bar without jumping ahead, going backwards, or exceeding the total.
    A pack that reports another total (a streamed one fetches ranges, not the whole archive) is
    scaled to its planned share.
    """

    def __init__(self, archives: Sequence[Archive], emit: Emitter | None) -> None:
        self._say = emitter(emit)
        self._lock = threading.Lock()
        self._planned_sizes = [_archive_size(archive) for archive in archives]
        self._sizes = [
            0 if _is_streamed_archive(archive) else size
            for archive, size in zip(archives, self._planned_sizes, strict=True)
        ]
        self._pack_done = [0] * len(self._sizes)
        self._total = sum(self._sizes)
        self._done = 0
        self._progress = 0.0
        self._foreground = 0

    def set_foreground(self, index: int) -> None:
        """Mark ``index`` as the foreground pack whose step events belong in the header."""
        with self._lock:
            self._foreground = index

    def finished(self, index: int) -> None:
        """Count pack ``index`` as fully downloaded (including packs reused from cache)."""
        with self._lock:
            size = self._sizes[index]
        if size > 0:
            self._advance(index, size, {"stage": "download"})

    def _advance(self, index: int, done: int, data: Mapping[str, Any]) -> None:
        with self._lock:
            size = self._sizes[index]
            if size <= 0:
                return
            clamped = max(0, min(done, size))
            if clamped <= self._pack_done[index]:
                return
            self._pack_done[index] = clamped
            overall = min(self._total, sum(self._pack_done))
            if overall <= self._done:
                return
            self._done = overall
            self._progress = max(self._progress, overall / self._total)
            sizes = f"{diskspace.human_size(overall)} / {diskspace.human_size(self._total)}"
            self._say(
                Event(
                    "progress",
                    f"download: {sizes}",
                    progress=self._progress,
                    data={**data, "done": overall, "total": self._total},
                )
            )

    def sink(self, index: int) -> Emitter:
        """The emitter pack ``index`` reports to: its download progress adds into overall."""

        def forward(event: Event) -> None:
            data = event.data if isinstance(event.data, dict) else {}
            if event.kind == "step":
                with self._lock:
                    if index != self._foreground:
                        return
                    self._say(event)
                return
            if event.kind != "progress" or data.get("stage") != "download":
                self._say(event)
                return
            done = int(data.get("done") or 0)
            reported = int(data.get("total") or 0)
            with self._lock:
                size = self._sizes[index]
                if size <= 0:
                    adopted = self._planned_sizes[index] or (reported if reported > 0 else 0)
                    if adopted > 0:
                        self._sizes[index] = adopted
                        self._total += adopted
                        size = adopted
                    elif self._total > 0:
                        return
                    else:
                        if done > self._done:
                            self._done = done
                            self._say(event)
                        return
            if reported > 0 and reported != size:
                done = done * size // reported
            self._advance(index, done, data)

        return forward


def _archive_size(archive: Archive) -> int:
    """The bytes an archive's download moves, from the plan (0 when the plan does not say)."""
    if archive.parts:
        return sum(int(_transfer_size(part) or 0) for part in archive.parts)
    return int(_transfer_size(archive.source) or 0)


class _CombinedCancel:
    """A cancellation token set by either the caller or a sync-local stop."""

    def __init__(self, user: Cancel | None, local: Cancel) -> None:
        self._user = user
        self._local = local

    @property
    def cancelled(self) -> bool:
        return self._local.cancelled or (self._user is not None and self._user.cancelled)

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise Cancelled("sync cancelled")


def _remove_file(path: Path) -> None:
    for candidate in (path, Path(f"{path}.part")):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _caused_by_oserror(exc: BaseException) -> bool:
    """Whether ``exc``, or anything it was raised from, is an ``OSError``.

    ``download()`` wraps a full disk (``ENOSPC``) in a :class:`DownloadError`, which
    :func:`_download_remote` wraps again in a :class:`DirectError`, so the direct cause alone
    cannot tell a full disk (keep the resumable ``.part``) from corrupt bytes (drop them).
    """
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, OSError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _archive_at_fault(exc: BaseException) -> bool:
    """Whether a failed unpack says the cached archive is bad, so it is fetched afresh.

    Not when a local write failed (a full disk, see :func:`_caused_by_oserror`) and not when
    the install folder blocked a member (:class:`InstallPathError`): the archive was verified
    and fetching it again would fail the same way (#2011).
    """
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, OSError | InstallPathError):
            return False
        seen.add(id(cause))
        cause = cause.__cause__
    return True


def _cache_root_of(path: Path) -> Path | None:
    """The ``.nadare-dl`` folder ``path`` lives under, if any."""
    parts = path.parts
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == DL_DIR:
            return Path(*parts[: index + 1])
    return None


def _refuse_cache_symlinks(
    path: Path, dl_dir: Path | None = None, what: str = "the download cache"
) -> None:
    """Refuse a cache path that a symlink now stands on, right before Nadare uses it.

    :func:`_cache_path` checks the components that exist while a pack is planned. The write, the
    unpack and the cleanup happen later, on other threads, so a link planted in that gap could
    send a download or an ``unlink`` outside the install folder (#963, SEC F3). Every step that
    touches the cache re-checks here. ``what`` names the folder in the error.
    """
    root = dl_dir if dl_dir is not None else _cache_root_of(path)
    if root is None:
        return
    try:
        relative = path.relative_to(root)
    except ValueError:
        return
    # The cache folder itself first: lstat follows links in every earlier component, so
    # a replaced .nadare-dl would otherwise pass every check below (Neon r1, packsec).
    probes = [root]
    for part in relative.parts:
        probes.append(probes[-1] / part)
    for probe in probes:
        try:
            mode = probe.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DirectError(f"cannot inspect {probe.name}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise DirectError(f"{probe.name} in {what} is a symlink; remove it and retry")


def _cache_write_guard(path: Path, dl_dir: Path | None = None) -> Callable[[Path], None] | None:
    """One reusable before-write symlink guard for a path inside an active download cache."""
    root = dl_dir if dl_dir is not None else _cache_root_of(path)
    if root is None:
        return None

    def guard(target: Path) -> None:
        _refuse_cache_symlinks(target, root)

    return guard


def _remove_cache_file(path: Path) -> None:
    """Remove one cached download, but never through a link planted below ``.nadare-dl``."""
    try:
        _refuse_cache_symlinks(path)
    except DirectError:
        log.warning(
            "not removing %s: a path component in the download cache is a symlink", path
        )
        return
    _remove_file(path)


def kept_path(name: str) -> str:
    """Where a kept archive lives, relative to the install dir (#2116).

    Under :data:`STATE_DIR`, so a publisher path can never reach it: the keeps are Nadare's.
    """
    return f"{STATE_DIR}/{KEEP_DIR}/{name}"


def _kept_relative(relative: str) -> str:
    """``relative`` when it names a folder under :data:`STATE_DIR`, else :class:`DirectError`."""
    text = str(relative)
    parts = text.split("/")
    if (
        "\\" in text
        or "\x00" in text
        or len(parts) < 2
        or parts[0] != STATE_DIR
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise DirectError(f"a kept archive must be under {STATE_DIR}/: {text!r}")
    return text


def _kept_archive_path(dest: Path, relative: str) -> Path:
    """The install path of a kept archive, refusing a link where Nadare will write or read."""
    path = dest / _kept_relative(relative)
    _refuse_cache_symlinks(path, dest / STATE_DIR, what=STATE_DIR)
    return path


def _keep_archive(dest: Path, relative: str, source: Path) -> Path:
    """Move a checked archive into the kept folder, so a later version can be patched (#2116)."""
    target = _kept_archive_path(dest, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    _refuse_cache_symlinks(target, dest / STATE_DIR, what=STATE_DIR)
    try:
        os.replace(source, target)
    except OSError as exc:
        raise DirectError(f"cannot keep {target.name} for the next update: {exc}") from exc
    return target


def _prune_kept(dest: Path, names: set[str]) -> None:
    """Remove kept archives of other versions once a sync finished (#2116)."""
    folder = dest / STATE_DIR / KEEP_DIR
    try:
        mode = folder.lstat().st_mode
    except OSError:
        return
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        return
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name in names:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            entry.unlink()
        except OSError:
            continue


class _JoinedFile(io.RawIOBase):
    """A read-only, seekable file over ordered parts, without joining them on disk.

    At most one part is open at a time; reads crossing a boundary are stitched
    together by :meth:`readinto`.
    """

    def __init__(self, paths: list[Path] | tuple[Path, ...]) -> None:
        super().__init__()
        self._paths = list(paths)
        self._sizes = [path.stat().st_size for path in self._paths]
        self._offsets: list[int] = []
        total = 0
        for size in self._sizes:
            self._offsets.append(total)
            total += size
        self.size = total
        self.name = self._paths[0].name if self._paths else "joined"
        self._pos = 0
        self._index = -1
        self._fh: io.BufferedReader | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def _close_part(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._index = -1

    def _open_at(self, pos: int) -> io.BufferedReader | None:
        index = -1
        for i, offset in enumerate(self._offsets):
            if offset <= pos < offset + self._sizes[i]:
                index = i
                break
        if index < 0:
            return None
        if index != self._index:
            self._close_part()
            self._fh = open(self._paths[index], "rb")
            self._index = index
        assert self._fh is not None
        self._fh.seek(pos - self._offsets[index])
        return self._fh

    def readinto(self, buffer: Any) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        view = memoryview(buffer).cast("B")
        wanted = len(view)
        written = 0
        while written < wanted and self._pos < self.size:
            fh = self._open_at(self._pos)
            if fh is None:
                break
            chunk = fh.read(wanted - written)
            if not chunk:
                break
            view[written : written + len(chunk)] = chunk
            written += len(chunk)
            self._pos += len(chunk)
        return written

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self.size + offset
        else:
            raise ValueError(f"invalid whence: {whence!r}")
        if target < 0:
            raise ValueError(f"negative seek position: {target}")
        self._pos = target
        return self._pos

    def tell(self) -> int:
        return self._pos

    def close(self) -> None:
        self._close_part()
        super().close()


def _hash_parts(
    paths: list[Path], rf: RemoteFile, name: str, cancel: Cancel | None = None
) -> None:
    """Verify the concatenation of ``paths`` against ``rf`` without joining it."""
    if cancel is not None:
        cancel.raise_if_cancelled()
    size = sum(path.stat().st_size for path in paths)
    algorithms = tuple(alg for alg in ("md5", "sha256") if getattr(rf, alg))
    hashers = {alg: hashlib.new(alg) for alg in algorithms}
    crc = 0
    wide = crc64.Crc64() if rf.crc64 is not None else None
    for path in paths:
        with open(path, "rb") as fh:
            while True:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                block = fh.read(1 << 20)
                if not block:
                    break
                for hasher in hashers.values():
                    hasher.update(block)
                crc = zlib.crc32(block, crc)
                if wide is not None:
                    wide.update(block)
    if cancel is not None:
        cancel.raise_if_cancelled()
    mismatch = rf.size is not None and size != rf.size
    if not mismatch:
        for alg, hasher in hashers.items():
            if hasher.hexdigest().lower() != str(getattr(rf, alg)).lower():
                mismatch = True
                break
    if not mismatch and rf.crc32 and f"{crc & 0xFFFFFFFF:08X}" != rf.crc32.upper():
        mismatch = True
    if not mismatch and wide is not None and wide.value != rf.crc64:
        mismatch = True
    if mismatch:
        raise DirectError(f"archive hash/size mismatch for {name}")


def _md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _crc32_file(path: Path) -> str:
    value = 0
    with open(path, "rb") as fh:
        while block := fh.read(1 << 20):
            value = zlib.crc32(block, value)
    return f"{value & 0xFFFFFFFF:08X}"


def _digest_pass(
    path: Path,
    algorithms: tuple[str, ...],
    want_crc: bool,
    cancel: Cancel | None,
    want_crc64: bool = False,
) -> tuple[dict[str, str], str, int | None]:
    """One read pass over ``path`` for every wanted digest, checking ``cancel`` per block.

    A resumed install re-hashes every file on disk (tens of GB on a NAS), so Cancel has to be
    able to stop it between blocks instead of waiting for the scan to end (#562).
    """
    hashers = {name: hashlib.new(name) for name in algorithms}
    crc = 0
    wide = crc64.Crc64() if want_crc64 else None
    with open(path, "rb") as fh:
        while True:
            if cancel is not None:
                cancel.raise_if_cancelled()
            block = fh.read(1 << 20)
            if not block:
                break
            for hasher in hashers.values():
                hasher.update(block)
            if want_crc:
                crc = zlib.crc32(block, crc)
            if wide is not None:
                wide.update(block)
    digests = {name: hasher.hexdigest() for name, hasher in hashers.items()}
    return digests, f"{crc & 0xFFFFFFFF:08X}", (wide.value if wide is not None else None)


def _verify_remote(
    path: Path, rf: RemoteFile, *, hashes: bool = True, cancel: Cancel | None = None
) -> bool:
    try:
        if cancel is not None:
            cancel.raise_if_cancelled()
        if not path.is_file():
            return False
        if rf.size is not None and path.stat().st_size != rf.size:
            return False
        if not hashes:
            return True
        algorithms = tuple(name for name in ("md5", "sha256") if getattr(rf, name))
        if not algorithms and not rf.crc32 and rf.crc64 is None:
            return True
        digests, crc, wide = _digest_pass(
            path, algorithms, bool(rf.crc32), cancel, want_crc64=rf.crc64 is not None
        )
        for name in algorithms:
            if digests[name].lower() != getattr(rf, name).lower():
                return False
        if rf.crc32 and crc != rf.crc32.upper():
            return False
        if rf.crc64 is not None and wide != rf.crc64:
            return False
    except OSError:
        return False
    return True


def _transfer_size(rf: RemoteFile) -> int | None:
    """The bytes a download of ``rf`` moves: the compressed size for a packed file."""
    return rf.packed.size if rf.packed is not None else rf.size


def _part_bytes(rf: RemoteFile, root: Path) -> int:
    """Bytes a stopped download of loose file ``rf`` left in its ``.part`` (#2281).

    The same name :func:`_download_remote` resumes: ``<name>.part``, or for a file being
    replaced ``<name>.nadare-new.part``. A packed file stages its own copy and counts 0."""
    if rf.packed is not None:
        return 0
    try:
        target = root / safe_relative_path(rf.path)
        staged = target.with_name(target.name + ".nadare-new") if target.exists() else target
        info = os.lstat(staged.with_name(staged.name + ".part"))
    except (OSError, DirectError):
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _packed_view(rf: RemoteFile) -> RemoteFile:
    """``rf``'s compressed bytes as a file of their own, for :func:`_verify_remote`."""
    packed = rf.packed
    assert packed is not None
    return RemoteFile(
        rf.path,
        rf.url,
        packed.size,
        md5=packed.md5,
        sha256=packed.sha256,
        headers=rf.headers,
        mirrors=rf.mirrors,
    )


def _declares_hash(rf: RemoteFile) -> bool:
    return bool(rf.md5 or rf.sha256 or rf.crc32 or rf.crc64 is not None)


def _unpack(codec: str, source: Path, target: Path, *, limit: int, cancel: Cancel | None) -> None:
    """Decompress ``source`` into ``target``; more than ``limit`` bytes is refused."""
    if codec != "gzip":  # _validate_plan refuses others; this is the last line
        raise DirectError(f"unsupported packing: {codec!r}")
    written = 0
    with gzip.open(source, "rb") as stream, open(target, "wb") as out:
        while True:
            if cancel is not None:
                cancel.raise_if_cancelled()
            block = stream.read(_STREAM_CHUNK)
            if not block:
                break
            written += len(block)
            if written > limit:
                raise DirectError(f"unpacked file is larger than {limit} bytes")
            out.write(block)
        out.flush()
        os.fsync(out.fileno())


#: 4xx statuses where another mirror host may still hold the object (per-host missing/blocked).
_FAILOVER_4XX = frozenset({403, 404})


def _candidate_urls(rf: RemoteFile) -> tuple[str, ...]:
    """Primary URL followed by any unique non-empty mirror URLs, in order."""
    if not rf.mirrors:
        return (rf.url,)
    seen = {rf.url}
    urls = [rf.url]
    for mirror in rf.mirrors:
        if mirror and mirror not in seen:
            seen.add(mirror)
            urls.append(mirror)
    return tuple(urls)


def _should_try_mirror(exc: DownloadError) -> bool:
    """Whether a failed download should fail over to the next mirror URL (#2118).

    Host/transport errors, 5xx, retryable 4xx (408/425/429), and per-host missing/blocked
    responses (403/404) fail over. Integrity mismatches, refused redirects, fatal local write
    errors (full disk/permissions), and other 4xx client errors do not.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(
            current,
            (
                download_module.IntegrityError,
                download_module.RedirectRefused,
                download_module.RangeUnsupported,
            ),
        ):
            return False
        if isinstance(current, OSError) and current.errno in download_module._FATAL_WRITE_ERRNOS:
            return False
        if isinstance(current, download_module.HTTPStatusError):
            return (
                download_module.transient_status(current.status)
                or current.status in _FAILOVER_4XX
            )
        current = current.__cause__
    return True


def _log_mirror_switch(
    rf: RemoteFile, failed_url: str, next_url: str, emit: Emitter | None
) -> None:
    src_host = _record_host(failed_url) or download_module.public_url(failed_url)
    dst_host = _record_host(next_url) or download_module.public_url(next_url)
    message = f"{rf.path}: {src_host} failed; trying backup host {dst_host}"
    log.warning("%s", message)
    emitter(emit)(Event("log", message))


def _result_matches_hashes(result: download_module.DownloadResult, rf: RemoteFile) -> bool:
    """Whether ``result`` already carries matching digests for every hash ``rf`` declares."""
    if rf.md5 and (not result.md5 or result.md5.lower() != rf.md5.lower()):
        return False
    if rf.crc32 and (not result.crc32 or result.crc32.upper() != rf.crc32.upper()):
        return False
    if rf.crc64 is not None and result.crc64 != rf.crc64:
        return False
    return True


def _trusted_matches(rf: RemoteFile, entry: Mapping[str, Any] | None) -> bool:
    """Whether a previously recorded file entry proves ``rf`` unchanged since the last sync.

    Requires matching size and every hash ``rf`` declares (size alone is never enough, #2281)."""
    if not isinstance(entry, Mapping) or rf.size is None or not _declares_hash(rf):
        return False
    size = entry.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size != rf.size:
        return False
    if rf.md5:
        rec_md5 = entry.get("md5")
        if not isinstance(rec_md5, str) or rec_md5.lower() != rf.md5.lower():
            return False
    if rf.crc64 is not None:
        rec_crc64 = entry.get("crc64")
        if isinstance(rec_crc64, bool) or not isinstance(rec_crc64, int) or rec_crc64 != rf.crc64:
            return False
    if rf.sha256:
        rec_sha = entry.get("sha256")
        if not isinstance(rec_sha, str) or rec_sha.lower() != rf.sha256.lower():
            return False
    if rf.crc32:
        rec_crc32 = entry.get("crc32")
        if not isinstance(rec_crc32, str) or rec_crc32.upper() != rf.crc32.upper():
            return False
    return True


def _download_with_mirrors(
    rf: RemoteFile,
    destination: Path,
    *,
    expected_size: int | None,
    expected_sha256: str | None,
    expected_md5: str | None = None,
    expected_crc32: str | None = None,
    expected_crc64: int | None = None,
    emit: Emitter | None,
    cancel: Cancel | None,
    pool: download_module.HttpClientPool | None,
    redirect_allowed: Callable[[str], bool] | None,
    dl_extra: Mapping[str, Any],
) -> Any:
    urls = _candidate_urls(rf)
    headers = dict(rf.headers)
    extra = dict(dl_extra)
    if expected_md5:
        extra["expected_md5"] = expected_md5
    if expected_crc32:
        extra["expected_crc32"] = expected_crc32
    if expected_crc64 is not None:
        extra["expected_crc64"] = expected_crc64
    for index, url in enumerate(urls):
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            return download(
                url,
                destination,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                headers=headers,
                emit=emit,
                cancel=cancel,
                resume=True,
                pool=pool,
                redirect_allowed=redirect_allowed,
                **extra,
            )
        except DownloadError as exc:
            if index + 1 >= len(urls) or not _should_try_mirror(exc):
                raise
            if cancel is not None:
                cancel.raise_if_cancelled()
            _log_mirror_switch(rf, url, urls[index + 1], emit)
    raise AssertionError("unreachable")  # pragma: no cover


def _valid_chunks(
    chunks: tuple[FileChunk, ...], size: int | None
) -> tuple[FileChunk, ...] | None:
    """Sorted ``chunks`` when they cover ``0..size-1`` contiguously with valid MD5s (#2117)."""
    if size is None or size <= 0 or not chunks:
        return None
    ordered = sorted(chunks, key=lambda c: (c.start, c.end))
    cursor = 0
    for chunk in ordered:
        if (
            isinstance(chunk.start, bool)
            or isinstance(chunk.end, bool)
            or chunk.start != cursor
            or chunk.end < chunk.start
            or chunk.end >= size
        ):
            return None
        md5 = str(chunk.md5 or "")
        if len(md5) != 32 or any(ch not in _MD5_HEX for ch in md5):
            return None
        cursor = chunk.end + 1
    return tuple(ordered) if cursor == size else None


def _bad_chunks_on_disk(
    path: Path,
    chunks: tuple[FileChunk, ...],
    size: int,
    cancel: Cancel | None,
) -> list[FileChunk] | None:
    """Chunks whose on-disk MD5 disagrees with ``chunks``; ``None`` if unreadable/wrong size."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    bad: list[FileChunk] = []
    try:
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                return None
            for chunk in chunks:
                remaining = chunk.end - chunk.start + 1
                digest = hashlib.md5()
                while remaining:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    block = fh.read(min(1 << 20, remaining))
                    if not block:
                        return None
                    digest.update(block)
                    remaining -= len(block)
                if digest.hexdigest().lower() != chunk.md5.lower():
                    bad.append(chunk)
    except OSError:
        return None
    return bad


def _is_fatal_repair_error(exc: BaseException) -> bool:
    """Errors during chunk repair that must fail immediately instead of falling back."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, download_module.RedirectRefused):
            return True
        if isinstance(current, OSError) and current.errno in download_module._FATAL_WRITE_ERRNOS:
            return True
        current = current.__cause__
    return False


def _download_range_with_mirrors(
    rf: RemoteFile,
    start: int,
    end: int,
    output: Any,
    *,
    expected_total: int,
    start_index: int,
    emit: Emitter | None,
    cancel: Cancel | None,
    pool: download_module.HttpClientPool | None,
    redirect_allowed: Callable[[str], bool] | None,
    on_progress: Callable[[int], None] | None,
) -> tuple[str, int]:
    urls = _candidate_urls(rf)
    headers = dict(rf.headers)
    for index in range(start_index, len(urls)):
        url = urls[index]
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            digest = download_module.download_range(
                url,
                start,
                end,
                output,
                expected_total=expected_total,
                headers=headers,
                cancel=cancel,
                redirect_allowed=redirect_allowed,
                pool=pool,
                on_progress=on_progress,
            )
            return digest, index
        except DownloadError as exc:
            if index + 1 >= len(urls) or not _should_try_mirror(exc):
                raise
            if cancel is not None:
                cancel.raise_if_cancelled()
            _log_mirror_switch(rf, url, urls[index + 1], emit)
    raise AssertionError("unreachable")  # pragma: no cover


def _repair_chunks(
    rf: RemoteFile,
    path: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    pool: download_module.HttpClientPool | None,
    redirect_allowed: Callable[[str], bool] | None,
    cache_root: Path | None,
) -> bool:
    """Repair a right-sized file on disk by Range-fetching only its bad chunks (#2117).

    Builds the repaired file in a sibling staged file and atomically replaces ``path`` only
    after every fetched chunk and the whole file pass verification. Returns ``True`` when
    repaired, ``False`` to fall back to a whole-file download. Raises on cancellation,
    refused redirects, or fatal disk errors.
    """
    chunks = _valid_chunks(rf.chunks, rf.size)
    if chunks is None or rf.size is None:
        return False
    size = rf.size
    bad_chunks = _bad_chunks_on_disk(path, chunks, size, cancel)
    if not bad_chunks:
        return False
    diskspace.check_space(path.parent, size)
    staged = path.with_name(path.name + ".nadare-new.part")
    _refuse_cache_symlinks(staged, cache_root)
    say = emitter(emit)
    bad_total = sum(c.end - c.start + 1 for c in bad_chunks)
    committed = False
    try:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        fd = os.open(staged, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "r+b") as out_fh:
            active_url = 0
            completed_bytes = 0
            for chunk in bad_chunks:
                if cancel is not None:
                    cancel.raise_if_cancelled()
                base = completed_bytes

                def report(done_in_chunk: int, *, offset: int = base) -> None:
                    download_module._emit_progress(
                        say, "download", offset + done_in_chunk, bad_total
                    )

                fetched_md5, active_url = _download_range_with_mirrors(
                    rf,
                    chunk.start,
                    chunk.end,
                    out_fh,
                    expected_total=size,
                    start_index=active_url,
                    emit=emit,
                    cancel=cancel,
                    pool=pool,
                    redirect_allowed=redirect_allowed,
                    on_progress=report,
                )
                if fetched_md5.lower() != chunk.md5.lower():
                    log.info(
                        "%s: repaired chunk %d-%d failed md5; falling back to full download",
                        rf.path,
                        chunk.start,
                        chunk.end,
                    )
                    return False
                completed_bytes += chunk.end - chunk.start + 1

            bad_ranges = {(c.start, c.end) for c in bad_chunks}
            src_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(src_fd, "rb") as src_fh:
                src_info = os.fstat(src_fh.fileno())
                if not stat.S_ISREG(src_info.st_mode) or src_info.st_size != size:
                    return False
                for chunk in chunks:
                    if (chunk.start, chunk.end) in bad_ranges:
                        continue
                    src_fh.seek(chunk.start)
                    out_fh.seek(chunk.start)
                    remaining = chunk.end - chunk.start + 1
                    while remaining:
                        if cancel is not None:
                            cancel.raise_if_cancelled()
                        block = src_fh.read(min(1 << 20, remaining))
                        if not block:
                            return False
                        out_fh.write(block)
                        remaining -= len(block)
            out_fh.flush()
            os.fsync(out_fh.fileno())

        if cancel is not None:
            cancel.raise_if_cancelled()
        if not _verify_remote(staged, rf, cancel=cancel):
            log.info(
                "%s: whole-file check failed after chunk repair; falling back to full download",
                rf.path,
            )
            return False
        if cancel is not None:
            cancel.raise_if_cancelled()
        _refuse_cache_symlinks(staged, cache_root)
        _refuse_cache_symlinks(path, cache_root)
        os.replace(staged, path)
        committed = True
        say(
            Event(
                "log",
                f"repaired {len(bad_chunks)} of {len(chunks)} chunks for {rf.path}",
                data={"chunk_repair_kept": max(0, size - bad_total)},
            )
        )
        return True
    except Cancelled:
        raise
    except DownloadError as exc:
        if _is_fatal_repair_error(exc):
            raise DirectError(f"download failed for {rf.path}: {exc}") from (
                download_module.scrub_exception(exc)
            )
        log.info("%s: chunk repair fell back to full download (%s)", rf.path, exc)
        return False
    except OSError as exc:
        if _is_fatal_repair_error(exc):
            raise DirectError(f"cannot repair {rf.path}: {exc}") from exc
        log.info("%s: chunk repair fell back to full download (%s)", rf.path, exc)
        return False
    finally:
        if not committed:
            _remove_cache_file(staged)


def _download_packed(
    rf: RemoteFile,
    path: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    pool: download_module.HttpClientPool | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
) -> None:
    """Fetch a :class:`Packed` file: download the compressed bytes (resumable), check them,
    unpack next to the target, check the file, then replace the target.

    The installed file is never touched until the new one checked out. A cancelled run keeps
    the compressed copy (or its ``.part``) so the next run does not fetch it again.
    """
    packed = rf.packed
    assert packed is not None
    cache_root = _cache_root_of(path)
    write_guard = _cache_write_guard(path, cache_root)
    _refuse_cache_symlinks(path, cache_root)
    if path.exists() and _declares_hash(rf) and _verify_remote(path, rf, cancel=cancel):
        return
    view = _packed_view(rf)
    staged = path.with_name(path.name + PACKED_SUFFIX)
    output = path.with_name(path.name + ".nadare-new.part")
    _refuse_cache_symlinks(staged, cache_root)
    staged_ok = staged.is_file() and _declares_hash(view) and _verify_remote(
        staged, view, cancel=cancel
    )
    need = int(rf.size or 0)
    if not staged_ok and packed.size:
        try:
            have = min(packed.size, Path(f"{staged}.part").stat().st_size)
        except OSError:
            have = 0
        need += packed.size - have
    if need:
        diskspace.check_space(path.parent, need)
    dl_extra: dict[str, Any] = {"before_write": write_guard} if write_guard is not None else {}
    for attempt in range(2):
        if staged_ok:
            break
        _refuse_cache_symlinks(staged, cache_root)
        try:
            _download_with_mirrors(
                rf,
                staged,
                expected_size=packed.size,
                expected_sha256=packed.sha256,
                emit=emit,
                cancel=cancel,
                pool=pool,
                redirect_allowed=redirect_allowed,
                dl_extra=dl_extra,
            )
        except DownloadError as exc:
            raise DirectError(f"download failed for {rf.path}: {exc}") from (
                download_module.scrub_exception(exc)
            )
        if _verify_remote(staged, view):
            break
        # A wrong resume base (an older .part) or a bad transfer: once more from scratch.
        _remove_cache_file(staged)
        if attempt:
            raise DirectError(f"hash mismatch for {rf.path} (as downloaded)")
    limit = rf.size if rf.size is not None else MAX_UNPACKED_BYTES
    _refuse_cache_symlinks(staged, cache_root)
    _refuse_cache_symlinks(output, cache_root)
    try:
        _unpack(packed.codec, staged, output, limit=limit, cancel=cancel)
    except Cancelled:
        _remove_cache_file(output)
        raise
    except DirectError:
        _remove_cache_file(output)
        _remove_cache_file(staged)
        raise
    except (OSError, EOFError, zlib.error) as exc:
        _remove_cache_file(output)
        _remove_cache_file(staged)
        raise DirectError(f"cannot unpack {rf.path}: {exc}") from exc
    except BaseException:
        _remove_cache_file(output)
        raise
    if not _verify_remote(output, rf):
        _remove_cache_file(output)
        _remove_cache_file(staged)
        raise DirectError(f"hash mismatch for {rf.path}")
    _refuse_cache_symlinks(output, cache_root)
    _refuse_cache_symlinks(path, cache_root)
    os.replace(output, path)
    _remove_cache_file(staged)


def _out_of_space(exc: BaseException) -> bool:
    """Whether ``exc``, or what caused it, is a full disk or an exceeded quota."""
    codes = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in codes:
            return True
        current = current.__cause__ or current.__context__
    return False


def _download_remote(
    rf: RemoteFile,
    path: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    pool: download_module.HttpClientPool | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
) -> None:
    if cancel is not None:
        cancel.raise_if_cancelled()
    # The plan-time check in :func:`_cache_path` can be stale by now: re-check before each
    # write-side step, including across remote_size(), _verify_remote() and download() retries.
    cache_root = _cache_root_of(path)
    write_guard = _cache_write_guard(path, cache_root)
    _refuse_cache_symlinks(path, cache_root)
    if rf.packed is not None:
        _download_packed(
            rf, path, emit=emit, cancel=cancel, pool=pool, redirect_allowed=redirect_allowed
        )
        return
    size = rf.size
    if size is None:
        # Some APIs report 0 for a multi-GB archive; ask the server instead of
        # falling back to the downloader's cap for undeclared sizes.
        size = remote_size(rf.url, headers=dict(rf.headers), redirect_allowed=redirect_allowed)
        _refuse_cache_symlinks(path, cache_root)
    preserve_existing = path.exists()
    if (
        preserve_existing
        and (rf.md5 or rf.sha256 or rf.crc32 or rf.crc64 is not None)
        and _verify_remote(path, rf, cancel=cancel)
    ):
        # Already here and verified against a declared hash (e.g. the archive kept after a
        # failed unpack): downloading it again would only double the bytes, and it needs no room.
        return
    if (
        preserve_existing
        and rf.chunks
        and _declares_hash(rf)
        and _repair_chunks(
            rf,
            path,
            emit=emit,
            cancel=cancel,
            pool=pool,
            redirect_allowed=redirect_allowed,
            cache_root=cache_root,
        )
    ):
        return
    temporary = path.with_name(path.name + ".nadare-new")
    destination = temporary if preserve_existing else path
    _refuse_cache_symlinks(destination, cache_root)
    if size:
        # Only what is still to be fetched needs room: a resumed download already holds its
        # .part bytes. A replacement keeps the old file until the new one is verified, so it
        # needs the whole new size (#853).
        have = 0
        if not preserve_existing:
            try:
                have = min(size, destination.with_name(destination.name + ".part").stat().st_size)
            except OSError:
                have = 0
        # A ranged download needs one span more than the file while it joins (audit 11-30).
        diskspace.check_space(path.parent, size - have + download_module.join_room(rf.url, size))
    dl_extra: dict[str, Any] = {"before_write": write_guard} if write_guard is not None else {}
    try:
        result = _download_with_mirrors(
            rf,
            destination,
            expected_size=size,
            expected_sha256=rf.sha256,
            expected_md5=rf.md5,
            expected_crc32=rf.crc32,
            expected_crc64=rf.crc64,
            emit=emit,
            cancel=cancel,
            pool=pool,
            redirect_allowed=redirect_allowed,
            dl_extra=dl_extra,
        )
        if rf.md5 or rf.crc32 or rf.crc64 is not None:
            if isinstance(result, download_module.DownloadResult) and _result_matches_hashes(
                result, rf
            ):
                pass
            elif not _verify_remote(destination, rf):
                raise DirectError(f"hash mismatch for {rf.path}")
        if preserve_existing:
            _refuse_cache_symlinks(temporary, cache_root)
            _refuse_cache_symlinks(path, cache_root)
            os.replace(temporary, path)
    except DirectError:
        # A corrupt staged copy must never remove the installed file.
        _remove_cache_file(destination)
        _remove_cache_file(destination.with_name(destination.name + ".part"))
        raise
    except DownloadError as exc:
        # A full disk keeps what arrived, as a plain download does (#1854): once the user
        # makes room, the next try resumes instead of starting over. download() fails before
        # it promotes the .part, so there is no finished staged copy to drop then.
        if preserve_existing and not _out_of_space(exc):
            _remove_cache_file(temporary)
            _remove_cache_file(temporary.with_name(temporary.name + ".part"))
        raise DirectError(f"download failed for {rf.path}: {exc}") from (
            download_module.scrub_exception(exc)
        )
    except BaseException:
        # Cancellation or a local write error keeps the .part for resume.
        raise


#: Most member names (with size and CRC-32) one ``.done`` record keeps.
_MAX_RECORDED_MEMBERS = 100_000


def _done_record(
    plan: Plan,
    archive: Archive,
    members: Sequence[str] | None = None,
    *,
    verified_hashes: bool = True,
    pin: ArchivePin | None = None,
    sequence: int | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "game": plan.game_tag,
        "version": plan.version,
        "url": archive.source.url,
    }
    if archive.slot:
        record["slot"] = archive.slot
    if archive.additive:
        record["additive"] = True
    if sequence is not None:
        # The order receipts were applied, so a delta's last update wins regardless of mtimes.
        record["sequence"] = sequence
    for name in ("md5", "sha256", "crc32"):
        value = getattr(archive.source, name)
        if value:
            record[name if verified_hashes else f"declared_{name}"] = value.lower()
    if not verified_hashes:
        # A streamed install read only the ranges it needed, so the index's
        # whole-archive hash was never computed. Say what was checked instead.
        record["verified"] = "pin" if pin is not None else "members"
    if pin is not None:
        record["pin_block_size"] = pin.block_size
        record["pin_fingerprint"] = pin.fingerprint()
    if members is not None:
        sorted_members = sorted(set(members))
        recorded_members = sorted_members[:_MAX_RECORDED_MEMBERS]
        record["members"] = recorded_members
        if len(sorted_members) > _MAX_RECORDED_MEMBERS:
            record["members_truncated"] = True
    return record


def _same_version(recorded: object, current: str) -> bool:
    """Whether an archive recorded at ``recorded`` is current for ``current`` (#866)."""
    return versions_equal(recorded, current)


def _archive_done(plan: Plan, archive: Archive, dest: Path, *, hashes: bool = False) -> bool:
    name = safe_relative_path(archive.name)
    record_path = dest / STATE_DIR / f"{name}.done"
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    if record.get("url") != archive.source.url:
        return False
    # Check the cheap parts of the record before the expensive member match: a record that
    # already disagrees must not cost a full hash pass over the installed packs.
    if record.get("members_truncated") and not _all_members_present(record_path, dest):
        return False  # the record lists only part of the archive (#906)
    if archive.stream:
        pin = _pin_for(archive)
        if pin is not None and record.get("pin_fingerprint") != pin.fingerprint():
            return False  # installed under another (or no) pin: verify again against this one
    streamed = record.get("verified") in ("members", "pin")
    if streamed and not isinstance(record.get("member_crc32"), dict):
        return False  # a streamed record is only worth as much as its member CRCs
    for name in ("md5", "sha256", "crc32"):
        expected = getattr(archive.source, name)
        actual = record.get(f"declared_{name}" if streamed else name)
        if expected is None:
            if actual not in (None, ""):
                return False
        elif not isinstance(actual, str) or actual.lower() != expected.lower():
            return False
    members = record.get("members")
    member_crcs: dict[str, Any] | None = None
    if members is not None:
        if not isinstance(members, list):
            return False
        member_sizes = record.get("member_sizes")
        member_crcs = record.get("member_crc32")
        if member_sizes is not None and not isinstance(member_sizes, dict):
            return False
        if member_crcs is not None and not isinstance(member_crcs, dict):
            return False
        for member in members:
            if not isinstance(member, str):
                return False
            try:
                path = dest / safe_relative_path(member)
            except DirectError:
                return False
            try:
                if not path.is_file():
                    return False
                if member_sizes is not None:
                    expected_size = member_sizes.get(member)
                    if (
                        isinstance(expected_size, bool)
                        or not isinstance(expected_size, int)
                        or expected_size < 0
                        or path.stat().st_size != expected_size
                    ):
                        return False
            except OSError:
                return False
    if not _same_version(record.get("version"), plan.version):
        if directslices.matches(archive, record, dest, hashes=hashes):
            if hashes:
                # The manifest moved but this pack is unchanged, and its members were just
                # verified: record the new version so the next check takes the cheap path.
                record["version"] = plan.version
                try:
                    _check_work_dirs(dest)
                    _write_record(record_path, record)
                except (DirectError, OSError):
                    pass  # a failed refresh is harmless: the next check matches again
                member_crcs = None  # the member match already hashed every file
        elif (
            archive.dest_prefix
            and archive.unwrap == ("zip",)
            and bool(archive.source.md5 or archive.source.sha256)
            and not record.get("members_truncated")
            and isinstance(members, list)
            and bool(members)
            and isinstance(record.get("member_sizes"), dict)
            and isinstance(member_crcs, dict)
        ):
            # A hashed zip archive with dest_prefix (e.g. GFL2 .gf) whose URL, whole-archive
            # hash, and recorded members still match need not be re-downloaded on a manifest
            # bump (#2125).
            dest_dir = safe_relative_path(archive.dest_prefix.rstrip("/")) + "/"
            if not all(m.startswith(dest_dir) for m in members):
                return False
        else:
            return False
    if hashes and member_crcs is not None and members is not None:
        for member in members:
            expected_crc = member_crcs.get(member)
            if (
                not isinstance(expected_crc, str)
                or _crc32_file(dest / safe_relative_path(member)) != expected_crc.upper()
            ):
                return False
    return True


def _case_insensitive(folder: Path) -> bool:
    """Whether ``folder`` takes names differing only in case for one file (#2015).

    exFAT (a Steam Deck SD card), NTFS and casefold folders do; a normal Linux folder does not.
    A private probe file is made and looked up with its case swapped, then removed.
    """
    try:
        fd, probe = tempfile.mkstemp(prefix=".nadare-CaseProbe-", dir=folder)
    except OSError:
        return False
    os.close(fd)
    try:
        head, name = os.path.split(probe)
        return os.path.lexists(os.path.join(head, name.swapcase()))
    finally:
        with contextlib.suppress(OSError):
            os.unlink(probe)


def _refuse_case_pairs(paths: Iterable[str], folder: Path) -> None:
    """Refuse files whose names differ only in case where ``folder`` ignores case (#2015).

    There the pair is one file: one would be lost while the receipt said complete. Only a
    plan or archive that holds such a pair pays for the probe.
    """
    first: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    for path in paths:
        other = first.setdefault(path.casefold(), path)
        if other != path:
            pairs.append((other, path))
    if not pairs or not _case_insensitive(folder):
        return
    one, two = pairs[0]
    more = f" ({len(pairs)} such pairs)" if len(pairs) > 1 else ""
    raise DirectError(
        f"{one!r} and {two!r} differ only in case, and {folder} does not tell case apart, "
        f"so one would overwrite the other{more}"
    )


def _zip_entries(
    zf: zipfile.ZipFile, strip_prefix: str = "", dest_prefix: str = ""
) -> list[tuple[zipfile.ZipInfo, str]]:
    prefix_dir = safe_relative_path(strip_prefix.rstrip("/")) if strip_prefix else ""
    prefix = f"{prefix_dir}/" if prefix_dir else ""
    dest_dir = safe_relative_path(dest_prefix.rstrip("/")) if dest_prefix else ""
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    for info in zf.infolist():
        if stat.S_ISLNK((info.external_attr >> 16) & 0xFFFF):
            raise DirectError(f"zip member is a symlink: {info.filename!r}")
        relative = safe_relative_path(info.filename)
        if prefix:
            if relative == prefix_dir and info.is_dir():
                continue
            if not relative.startswith(prefix):
                raise DirectError(f"zip member {info.filename!r} is outside prefix {prefix!r}")
            relative = safe_relative_path(relative[len(prefix) :])
        if dest_dir:
            relative = safe_relative_path(f"{dest_dir}/{relative}")
        entries.append((info, relative))
    return entries


class _CancelReader:
    """Wraps a stream so each read first checks the cancel token."""

    def __init__(self, stream: Any, cancel: Cancel | None) -> None:
        self._stream = stream
        self._cancel = cancel

    def read(self, size: int = -1) -> bytes:
        if self._cancel is not None:
            self._cancel.raise_if_cancelled()
        return self._stream.read(size)


def _extract_zip_to(
    zip_path: Path | _JoinedFile,
    target: Path,
    cancel: Cancel | None = None,
    *,
    strip_prefix: str = "",
    dest_prefix: str = "",
) -> list[str]:
    """Extract ``zip_path`` into ``target`` and return its relative file paths.

    ``cancel`` is checked between blocks, so a cancelled install stops mid-archive (#929).
    """
    try:
        written: list[str] = []
        with zipfile.ZipFile(zip_path) as zf:
            entries = _zip_entries(zf, strip_prefix, dest_prefix)
            target.mkdir(parents=True, exist_ok=True)
            _refuse_case_pairs((rel for info, rel in entries if not info.is_dir()), target)
            for info, relative in entries:
                out = _safe_destination_path(target, relative, directory=info.is_dir())
                if info.is_dir():
                    out.mkdir(parents=True, exist_ok=True)
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(_CancelReader(src, cancel), dst, 1 << 20)
                written.append(relative)
        return written
    except DirectError:
        raise
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        ValueError,
        zlib.error,  # a broken deflate stream (audit 11-30 P02 F7)
        lzma.LZMAError,
        NotImplementedError,  # deflate64, a newer zip version, an encryption flag
    ) as exc:
        # ValueError: a truncated split pack makes zipfile seek before the start of the
        # joined parts (_JoinedFile), where a plain file would raise OSError (sim-pack 1126).
        name = getattr(zip_path, "name", "archive")
        raise DirectError(f"cannot extract {name}: {exc}") from exc


def _safe_destination_path(
    dest: Path, relative: str, *, directory: bool | None = None
) -> Path:
    """Return a destination path that has no symlinked components below ``dest``.

    ``directory`` says what the caller is about to write there: a file may not replace an
    existing folder (or a folder an existing file), so a hostile plan gets a clear error and
    the item already on disk stays untouched.
    """
    relative = safe_relative_path(relative)
    dest_real = Path(os.path.realpath(dest))
    target = dest / relative
    parts = relative.split("/")
    current = dest
    for index, part in enumerate(parts):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DirectError(f"cannot inspect install path {relative!r}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise InstallPathError(f"symlink in install path {relative!r}")
        if index < len(parts) - 1:
            if not stat.S_ISDIR(mode):
                raise InstallPathError(
                    f"cannot install {relative!r}: {part!r} is not a folder"
                )
        elif directory is True and not stat.S_ISDIR(mode):
            raise InstallPathError(f"cannot install folder {relative!r}: a file is in the way")
        elif directory is False and not stat.S_ISREG(mode):
            raise InstallPathError(f"cannot install file {relative!r}: a folder is in the way")
    try:
        parent_real = Path(os.path.realpath(target.parent))
        if os.path.commonpath((str(dest_real), str(parent_real))) != str(dest_real):
            raise DirectError(f"install path escapes root: {relative!r}")
    except ValueError as exc:
        raise DirectError(f"install path escapes root: {relative!r}") from exc
    return target


def _installed_copy_matches(path: Path, expected: tuple[int, str]) -> bool:
    """Whether ``path`` still is the regular file a finished pack recorded (size and CRC-32)."""
    size, crc = expected
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        return _crc32_file(path) == crc.upper()
    except OSError:
        return False


def _keep_installed(
    target: Path, relative: str, keep: Mapping[str, tuple[int, str]] | None
) -> bool:
    """Whether ``target`` already belongs to a later installed pack and must stay untouched."""
    return (
        keep is not None
        and relative in keep
        and _installed_copy_matches(target, keep[relative])
    )


def _merge_tree(
    source: Path,
    dest: Path,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> None:
    """Move every item of ``source`` into ``dest``.

    ``keep`` names files (relative path to the recorded size and CRC-32) a later pack of the
    plan already installed: those stay as they are, because packs are applied in plan order and
    the later pack's copy is the one an uninterrupted sync ends with.
    """
    items = [
        (path, path.relative_to(source).as_posix(), path.is_dir())
        for path in sorted(source.rglob("*"))
    ]
    # Check every item before moving any: a collision must not leave a half-merged install.
    for _path, relative, is_dir in items:
        _safe_destination_path(dest, relative, directory=is_dir)
    dest.mkdir(parents=True, exist_ok=True)
    if changed is not None and items:
        changed.set()  # the first file of the install is about to be replaced (#1826)
    for path, relative, is_dir in items:
        target = _safe_destination_path(dest, relative, directory=is_dir)
        if is_dir:
            target.mkdir(parents=True, exist_ok=True)
            continue
        if _keep_installed(target, relative, keep):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(path, target)
        except OSError as exc:
            raise DirectError(f"cannot move {relative} into the install: {exc}") from exc


def _extract_zip_into_dest(
    zip_path: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None = None,
    *,
    strip_prefix: str = "",
    dest_prefix: str = "",
    changed: threading.Event | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    staging = Path(tempfile.mkdtemp(prefix="extract-", dir=dl_dir))
    try:
        members = _extract_zip_to(
            zip_path, staging, cancel, strip_prefix=strip_prefix, dest_prefix=dest_prefix
        )
        if cancel is not None:
            cancel.raise_if_cancelled()  # nothing half-extracted reaches the install
        _merge_tree(staging, dest, changed, keep=keep)
        return members
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _extract_slices_into_dest(
    pack: Path | _JoinedFile,
    members: tuple[Member, ...],
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None = None,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    pack_size = pack.size if isinstance(pack, _JoinedFile) else pack.stat().st_size
    for member in members:
        if member.offset + member.size > pack_size:
            raise DirectError(
                f"slice {member.path!r} runs past the end of the pack "
                f"({member.offset + member.size} > {pack_size})"
            )
    _refuse_case_pairs((member.path for member in members), dest)  # as a zip does (#2322)

    staging = Path(tempfile.mkdtemp(prefix="slices-", dir=dl_dir))
    joined = isinstance(pack, _JoinedFile)
    fh = pack if joined else open(pack, "rb")
    try:
        for member in members:
            relative = safe_relative_path(member.path)
            out = _safe_destination_path(staging, relative, directory=False)
            out.parent.mkdir(parents=True, exist_ok=True)
            hashers = {}
            if member.md5:
                hashers["md5"] = hashlib.md5()
            if member.crc32:
                hashers["crc32"] = 0
            fh.seek(member.offset)
            remaining = member.size
            with open(out, "wb") as dst:
                while remaining:
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    block = fh.read(min(1 << 20, remaining))
                    if not block:
                        raise DirectError(
                            f"slice {member.path!r} ended before {member.size} bytes"
                        )
                    dst.write(block)
                    remaining -= len(block)
                    if "md5" in hashers:
                        hashers["md5"].update(block)
                    if "crc32" in hashers:
                        hashers["crc32"] = zlib.crc32(block, hashers["crc32"])
            if "md5" in hashers:
                if hashers["md5"].hexdigest().lower() != member.md5.lower():
                    raise DirectError(f"md5 mismatch for slice {member.path!r}")
            if "crc32" in hashers:
                if f"{hashers['crc32'] & 0xFFFFFFFF:08X}" != member.crc32.upper():
                    raise DirectError(f"crc32 mismatch for slice {member.path!r}")
        if cancel is not None:
            cancel.raise_if_cancelled()
        _merge_tree(staging, dest, changed, keep=keep)
        return [safe_relative_path(member.path) for member in members]
    finally:
        if not joined:
            fh.close()
        shutil.rmtree(staging, ignore_errors=True)


def _extract_7z_into_dest(
    source: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    staging = Path(tempfile.mkdtemp(prefix="extract-", dir=dl_dir))
    try:
        if isinstance(source, Path):
            with open(source, "rb") as fh:
                entries = sevenz.list_entries(fh)
                _refuse_case_pairs((e.path for e in entries if not e.is_dir), dest)  # (#2322)
                fh.seek(0)
                sevenz.extract(fh, staging, cancel=cancel)
        else:
            entries = sevenz.list_entries(source)
            _refuse_case_pairs((e.path for e in entries if not e.is_dir), dest)
            source.seek(0)
            sevenz.extract(source, staging, cancel=cancel)
        _merge_tree(staging, dest, changed, keep=keep)
        return [entry.path for entry in entries if not entry.is_dir]
    except (sevenz.SevenZipError, OSError) as exc:
        raise DirectError(f"cannot extract the 7z archive: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _extract_hdiff_into_dest(
    source: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    """A full-install HDiffPatch diff (Duet Night Abyss), unpacked by :mod:`hdiffsf`."""
    if not isinstance(source, Path):
        raise DirectError("a full-install diff in parts is not supported")
    staging = Path(tempfile.mkdtemp(prefix="extract-", dir=dl_dir))
    try:
        members = hdiffsf.extract(source, staging, cancel=cancel)
        _merge_tree(staging, dest, changed, keep=keep)
        return members
    except hdiffsf.HDiffError as exc:
        raise DirectError(f"cannot unpack {source.name}: {exc}") from exc
    except OSError as exc:
        raise DirectError(f"cannot unpack {source.name}: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _extract_hdiff_delta_into_dest(
    source: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    """An incremental HDiffPatch directory diff (Duet Night Abyss), staged then swapped."""
    if not isinstance(source, Path):
        raise DirectError("an incremental diff in parts is not supported")
    staging = Path(tempfile.mkdtemp(prefix="extract-", dir=dl_dir))
    try:
        members = hdiffsf.apply_dir(source, dest, staging, cancel=cancel)
        _merge_tree(staging, dest, changed, keep=keep)
        return members
    except (hdiffsf.HDiffError, OSError) as exc:
        raise DirectError(f"cannot apply {source.name}: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _unwrap(
    archive: Archive,
    source: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None = None,
    changed: threading.Event | None = None,
    *,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str]:
    if archive.unwrap == ("hdiff",):
        return _extract_hdiff_into_dest(source, dest, dl_dir, cancel, changed, keep=keep)
    if archive.unwrap == ("hdiff-delta",):
        return _extract_hdiff_delta_into_dest(source, dest, dl_dir, cancel, changed, keep=keep)
    if archive.unwrap == ("7z",):
        return _extract_7z_into_dest(source, dest, dl_dir, cancel, changed, keep=keep)
    if archive.unwrap == ("slices",):
        return _extract_slices_into_dest(
            source, archive.members, dest, dl_dir, cancel, changed, keep=keep
        )
    if archive.unwrap == ("zip",):
        return _extract_zip_into_dest(
            source,
            dest,
            dl_dir,
            cancel,
            strip_prefix=archive.strip_prefix,
            dest_prefix=archive.dest_prefix,
            changed=changed,
            keep=keep,
        )
    if archive.unwrap != ("zip", "zip"):
        raise DirectError(f"unsupported archive unwrap for {archive.name}: {archive.unwrap!r}")

    outer = Path(tempfile.mkdtemp(prefix="outer-", dir=dl_dir))
    try:
        _extract_zip_to(source, outer, cancel)
        regular = [path for path in outer.rglob("*") if path.is_file()]
        if len(regular) != 1:
            raise DirectError(
                f"nested archive {archive.name} must contain exactly one file, "
                f"found {len(regular)}"
            )
        inner = regular[0]
        if archive.inner_crc32 and _crc32_file(inner) != archive.inner_crc32.upper():
            raise DirectError(f"inner crc32 mismatch for {archive.name}")
        members = _extract_zip_into_dest(
            inner,
            dest,
            dl_dir,
            cancel,
            strip_prefix=archive.strip_prefix,
            dest_prefix=archive.dest_prefix,
            changed=changed,
            keep=keep,
        )
        if archive.keep_as:
            # The inner archive is what a later version's patch applies to, so it is moved
            # out of the staging folder instead of being deleted with it (#2116).
            _keep_archive(dest, archive.keep_as, inner)
        return members
    finally:
        shutil.rmtree(outer, ignore_errors=True)


def _write_record(record_path: Path, record: Mapping[str, Any]) -> None:
    """Atomically and durably replace one ``.done`` record with ``record``.

    A unique temp file, fsync and a folder sync: a power loss must not leave an empty receipt
    (#2322). A link at the record's name is replaced, never followed.
    """
    atomicfile.write(
        record_path, json.dumps(record), mode=0o644, make_parent=True, sync_dir=True
    )


def _next_apply_sequence(dest: Path) -> int:
    """One past the highest sequence among this install's receipts."""
    state = dest / STATE_DIR
    highest = 0
    try:
        candidates = state.rglob("*.done")
        for record_path in candidates:
            record = _read_done(record_path)
            if record is None:
                continue
            value = record.get("sequence")
            if isinstance(value, int) and not isinstance(value, bool) and value > highest:
                highest = value
    except OSError:
        pass
    return highest + 1


def _write_done(
    plan: Plan,
    archive: Archive,
    dest: Path,
    members: Sequence[str] | None = None,
    *,
    verified_hashes: bool = True,
    pin: ArchivePin | None = None,
    member_crcs: Mapping[str, str] | None = None,
) -> None:
    """Record ``archive`` as installed in ``dest``.

    ``member_crcs`` holds CRC-32s already checked against the files on disk (a streamed zip
    member checked while it was written); every other member is read to get its CRC-32
    (#2015 P02 F8).
    """
    name = safe_relative_path(archive.name)
    _check_work_dirs(dest)
    record_path = dest / STATE_DIR / f"{name}.done"
    record = _done_record(
        plan,
        archive,
        members,
        verified_hashes=verified_hashes,
        pin=pin,
        sequence=_next_apply_sequence(dest),
    )
    if members is not None:
        record["member_sizes"] = {
            member: (dest / safe_relative_path(member)).stat().st_size
            for member in record["members"]
        }
        known = member_crcs or {}
        record["member_crc32"] = {
            member: _known_crc(known.get(member)) or _crc32_file(dest / safe_relative_path(member))
            for member in record["members"]
        }
    _write_record(record_path, record)
    _write_member_list(record_path, members if record.get("members_truncated") else None)


def _known_crc(value: object) -> str | None:
    """``value`` as an 8-digit upper-case CRC-32, else ``None`` (then the file is read)."""
    if isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{8}", value):
        return value.upper()
    return None


def _member_list_path(record_path: Path) -> Path:
    return record_path.with_name(record_path.name.removesuffix(".done") + ".members")


def _write_member_list(record_path: Path, members: Sequence[str] | None) -> None:
    """Keep every member name of an archive whose record is cut at the cap, one per line.

    The record keeps size and CRC for the first members only; this list lets a later check still
    see that every file is there, so a truncated record is not proof of a complete install."""
    sidecar = _member_list_path(record_path)
    if members is None:
        sidecar.unlink(missing_ok=True)
        return
    data = "".join(f"{name}\n" for name in sorted(set(members)))
    fd, temporary_name = tempfile.mkstemp(
        dir=str(sidecar.parent), prefix=f".{sidecar.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, sidecar)
    finally:
        temporary.unlink(missing_ok=True)


def _all_members_present(record_path: Path, dest: Path) -> bool:
    try:
        names = _member_list_path(record_path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    if not names:
        return False
    for name in names:
        try:
            if not (dest / safe_relative_path(name)).is_file():
                return False
        except DirectError:
            return False
    return True


def _stream_member_current(path: Path, info: zipfile.ZipInfo) -> bool:
    """True when ``path`` is the regular file described by ``info``."""
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != info.file_size:
            return False
        return int(_crc32_file(path), 16) == (info.CRC & 0xFFFFFFFF)
    except OSError:
        return False


def _pin_for(archive: Archive) -> ArchivePin | None:
    """The archive's pin, but only when it describes these exact parts."""
    pin = archive.pin
    if pin is None:
        return None
    parts = archive.parts or (archive.source,)
    return pin if pin.matches(parts, archive.source.md5) else None


def _verify_pinned_file(
    archive: Archive, part: PinPart, path: Path, pin: ArchivePin
) -> None:
    """Check a whole downloaded part against its pin, before it is unpacked."""
    try:
        archivepins.verify_file(path, part, pin.block_size)
    except archivepins.PinError as exc:
        raise DirectError(
            f"{archive.name}: the download does not match the published checksum list "
            f"({exc}). Nothing was installed: try again in a few minutes, and report it "
            "if it keeps happening."
        ) from exc


def _pin_mismatch_error(archive: Archive, exc: BlockMismatch) -> DirectError:
    total = len(archive.parts or (archive.source,))
    return DirectError(
        f"{archive.name}: the downloaded data does not match Nadare's checksum list "
        f"(part {exc.part_index + 1} of {total}, block {exc.block_index}, {exc.url}). "
        "Nothing from that block was installed. The publisher may have just updated "
        "the file: try again in a few minutes, and report it if it keeps happening."
    )


def _pin_needs_ranges(archive: Archive, exc: BaseException) -> DirectError:
    """A pinned archive is never installed from bytes that skipped the block checks."""
    return DirectError(
        f"{archive.name}: the server did not give the ranged reads needed to check the "
        f"download against Nadare's checksum list ({exc}). Nothing was installed; try again later."
    )


def _stream_reader(
    parts: Sequence[RemoteFile],
    headers: Mapping[str, str],
    cancel: Cancel | None,
    pin: ArchivePin | None = None,
    redirect_allowed: Callable[[str], bool] | None = None,
) -> RangeReader:
    ranges = [
        RangePart(rf.url, rf.size if rf.size is not None or pin is None else pin_part.size)
        for rf, pin_part in zip(parts, pin.parts if pin is not None else parts, strict=True)
    ]
    return RangeReader(
        ranges,
        headers=headers,
        block_size=pin.block_size if pin is not None else _STREAM_BLOCK,
        block_hashes=pin.block_hashes() if pin is not None else None,
        readahead=_STREAM_READAHEAD,
        cancel=cancel,
        redirect_allowed=redirect_allowed,
    )


def _balanced_runs(
    items: list[tuple[zipfile.ZipInfo, str]], limit: int
) -> list[list[tuple[zipfile.ZipInfo, str]]]:
    """Split ``items`` into at most ``limit`` contiguous, size-balanced runs."""
    if not items:
        return []
    if limit <= 1 or len(items) <= 1:
        return [items]

    sizes = [info.compress_size for info, _ in items]
    total = sum(sizes)
    biggest = max(range(len(items)), key=lambda index: sizes[index])
    if total > 0 and sizes[biggest] * 2 >= total:
        # One member dominates: keep it alone and split the two sides around it.
        remaining = limit - 1
        left = items[:biggest]
        right = items[biggest + 1 :]
        if left and right and remaining >= 2:
            left_limit = max(1, remaining // 2)
            right_limit = max(1, remaining - left_limit)
            return (
                _balanced_runs(left, left_limit)
                + [[items[biggest]]]
                + _balanced_runs(right, right_limit)
            )

    target = total / limit if total else len(items) / limit
    runs: list[list[tuple[zipfile.ZipInfo, str]]] = []
    current: list[tuple[zipfile.ZipInfo, str]] = []
    current_size = 0.0
    for item in items:
        if current and current_size >= target and len(runs) < limit - 1:
            runs.append(current)
            current = []
            current_size = 0.0
        current.append(item)
        current_size += item[0].compress_size
    if current:
        runs.append(current)
    return runs


def _cache_path(dl_dir: Path, relative: str) -> Path:
    """The cache file for a validated relative archive path, refusing any symlink on the way.

    ``_check_work_dirs`` only looks at ``.nadare-dl`` itself. An archive name may hold folders
    (Brown Dust 2 uses the publisher's relative file name), and a link planted at one of them, or
    at the file or its ``.part``, would send the download and the cleanup ``unlink`` outside the
    install folder (#963).
    """
    safe = safe_relative_path(relative)
    probe = dl_dir
    for part in Path(safe).parts:
        probe = probe / part
        for candidate in (probe, Path(f"{probe}.part")):
            try:
                mode = candidate.lstat().st_mode
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise DirectError(f"cannot inspect {candidate.name}: {exc}") from exc
            if stat.S_ISLNK(mode):
                raise DirectError(
                    f"{candidate.name} in the download cache is a symlink; remove it and retry"
                )
    return dl_dir / safe


def _check_work_dirs(dest: Path) -> None:
    """Refuse an install whose scratch or state folder is a symlink.

    ``.nadare-dl`` and ``.nadare`` hold the archive cache, staging and ``.done`` records, and a
    cleanup ``rmtree``s inside them: through a link that would write to, and delete from, a
    folder outside the install root.
    """
    for name in (DL_DIR, STATE_DIR):
        try:
            mode = (dest / name).lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DirectError(f"cannot inspect {name}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise DirectError(f"{name} in the install folder is a symlink; remove it and retry")
        if not stat.S_ISDIR(mode):
            raise DirectError(f"{name} in the install folder is not a folder")


#: Prefixes of the per-run staging folders created under ``.nadare-dl``.
_STAGING_PREFIXES = ("extract-", "slices-", "outer-")


def _sweep_stale_staging(root: Path) -> None:
    """Remove staging folders a killed run left in ``.nadare-dl``.

    Only called while the install lock is held, so nothing else is using them.
    """
    dl_dir = root / DL_DIR
    if dl_dir.is_symlink() or not dl_dir.is_dir():
        return
    try:
        entries = list(dl_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(_STAGING_PREFIXES) and not entry.is_symlink() and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)


def _cleanup_stream_dir(dest: Path) -> None:
    if (dest / DL_DIR).is_symlink():
        return  # never delete through a link
    stream_dir = dest / DL_DIR / "stream"
    shutil.rmtree(stream_dir, ignore_errors=True)
    try:
        (dest / DL_DIR).rmdir()
    except OSError:
        pass


def _install_streamed_zip(
    plan: Plan,
    archive: Archive,
    dest: Path,
    zf: zipfile.ZipFile,
    main_reader: RangeReader,
    parts: Sequence[RemoteFile],
    entries: list[tuple[zipfile.ZipInfo, str]],
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int,
    pin: ArchivePin | None = None,
    changed: threading.Event | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> None:
    """Write the members of an already-open remote zip into ``dest``."""
    _refuse_case_pairs((rel for info, rel in entries if not info.is_dir()), dest)  # (#2322)
    for info, relative in entries:
        if info.is_dir():
            _safe_destination_path(dest, relative, directory=True).mkdir(
                parents=True, exist_ok=True
            )

    todo: list[tuple[zipfile.ZipInfo, str]] = []
    #: Each member's CRC-32 as checked against the file on disk: the archive's own value (a
    #: written member is checked while it is read out of the zip, a current one before it is
    #: skipped), or the later pack's for a kept file. A name the zip holds twice is left out
    #: and read back, as before (#2015 P02 F8).
    crcs: dict[str, str] = {}
    twice: set[str] = set()
    for info, relative in entries:
        if info.is_dir():
            continue
        if relative in crcs:
            twice.add(relative)
        target = _safe_destination_path(dest, relative, directory=False)
        if keep is not None and _keep_installed(target, relative, keep):
            crcs[relative] = keep[relative][1]
            continue
        crcs[relative] = f"{info.CRC & 0xFFFFFFFF:08X}"
        if not _stream_member_current(target, info):
            todo.append((info, relative))
    for relative in twice:
        del crcs[relative]

    total = sum(info.file_size for info, _ in todo)
    diskspace.check_space(dest, total)

    say = emitter(emit)
    done = 0
    last_emit = 0
    lock = threading.Lock()

    def add_progress(amount: int) -> None:
        nonlocal done, last_emit
        with lock:
            done += amount
            if total and done - last_emit >= _STREAM_CHUNK:
                last_emit = done
                current = done
            else:
                return
        download_module._emit_progress(say, "install", current, total)

    def fetch_member(
        info: zipfile.ZipInfo,
        relative: str,
        local_zf: zipfile.ZipFile,
        stream_dir: Path,
        combined: _CombinedCancel,
    ) -> None:
        fd, name = tempfile.mkstemp(prefix="member-", suffix=".part", dir=stream_dir)
        os.close(fd)
        temporary = Path(name)
        try:
            with local_zf.open(info) as src, open(temporary, "wb") as dst:
                while True:
                    combined.raise_if_cancelled()
                    block = src.read(_STREAM_CHUNK)
                    if not block:
                        break
                    dst.write(block)
                    add_progress(len(block))
            out = _safe_destination_path(dest, relative, directory=False)
            out.parent.mkdir(parents=True, exist_ok=True)
            out = _safe_destination_path(dest, relative, directory=False)
            if changed is not None:
                changed.set()  # this member replaces a file of the install (#1826)
            os.replace(temporary, out)
        except Cancelled:
            _remove_file(temporary)
            raise
        except (zipfile.BadZipFile, zlib.error, OSError, RangeError) as exc:
            _remove_file(temporary)
            raise DirectError(
                f"cannot install zip member {relative!r} from {archive.name}: {exc}"
            ) from exc
        except BaseException:
            _remove_file(temporary)
            raise

    if todo:
        todo.sort(key=lambda item: item[0].header_offset)
        limit = max(1, min(workers, 4))
        runs = _balanced_runs(todo, limit)
        headers = dict(parts[0].headers) if parts else {}
        stream_dir = dest / DL_DIR / "stream"
        stream_dir.mkdir(parents=True, exist_ok=True)
        stop = Cancel()
        combined = _CombinedCancel(cancel, stop)

        def work(
            run: list[tuple[zipfile.ZipInfo, str]], own: bool
        ) -> None:
            local_reader = main_reader
            local_zf = zf
            try:
                if own:
                    try:
                        local_reader = _stream_reader(
                            parts,
                            headers,
                            combined,
                            pin=pin,
                            redirect_allowed=plan.redirect_allowed,
                        )
                        local_zf = zipfile.ZipFile(local_reader)
                    except RangeError as exc:
                        raise DirectError(
                            f"cannot read {archive.name} by range: {exc}"
                        ) from exc
                    except (zipfile.BadZipFile, OSError) as exc:
                        raise DirectError(
                            f"cannot open {archive.name} for streaming: {exc}"
                        ) from exc
                for info, relative in run:
                    combined.raise_if_cancelled()
                    fetch_member(info, relative, local_zf, stream_dir, combined)
            finally:
                if own:
                    if local_zf is not None:
                        local_zf.close()
                    if local_reader is not None:
                        local_reader.close()

        errors: list[BaseException] = []
        with ThreadPoolExecutor(
            initializer=download_module.inherit_transfer,
            initargs=(download_module.current_transfer(),),
            max_workers=len(runs),
        ) as pool:
            futures = [
                pool.submit(work, run, index > 0) for index, run in enumerate(runs)
            ]
            for future in as_completed(futures):
                try:
                    future.result()
                except BaseException as exc:
                    errors.append(exc)
                    stop.cancel()
                    for other in futures:
                        other.cancel()
        # A queued task cancelled to stop the rest raises FutureCancelled: that is the user's
        # cancel (or the first failure) taking effect, never an error of its own.
        for exc in errors:
            if not isinstance(exc, Cancelled | FutureCancelled):
                raise exc
        if errors:
            raise next((e for e in errors if isinstance(e, Cancelled)), Cancelled())

        if total:
            download_module._emit_progress(say, "install", total, total)

    _cleanup_stream_dir(dest)
    _write_done(
        plan,
        archive,
        dest,
        [relative for info, relative in entries if not info.is_dir()],
        verified_hashes=False,
        pin=pin,
        member_crcs=crcs,
    )


def _stream_zip_archive(
    plan: Plan,
    archive: Archive,
    dest: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int,
    pin: ArchivePin | None = None,
    changed: threading.Event | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str] | None:
    """Install ``archive`` by ranged reads straight off the server.

    The zip's central directory is read, every member is validated, files that
    already match are left untouched, and only the rest is fetched. The archive's
    declared md5/sha256 are *not* verified here: a whole-archive hash is
    impossible when only the needed ranges are fetched. Integrity rests on each
    member's own CRC-32 plus TLS, so the ``.done`` record keeps the declared
    hash under ``declared_*`` and marks the member CRCs as the verified part.
    An archive with a declared sha256 does not come this way: the caller falls
    back to the normal download, which checks the whole archive.
    Returns ``None`` when the server does not support range requests, so the
    caller can fall back to the normal download-then-unpack path.
    """
    parts: Sequence[RemoteFile] = archive.parts or (archive.source,)
    headers = dict(parts[0].headers) if parts else {}
    reader: RangeReader | None = None
    zf: zipfile.ZipFile | None = None
    try:
        try:
            reader = _stream_reader(
                parts, headers, cancel, pin=pin, redirect_allowed=plan.redirect_allowed
            )
        except RangeError as exc:
            if pin is not None:
                raise _pin_needs_ranges(archive, exc) from exc
            return None  # size unknown (HEAD refused) or no ranges: use the normal download
        try:
            zf = zipfile.ZipFile(reader)
        except RangeError as exc:
            if pin is not None:
                raise _pin_needs_ranges(archive, exc) from exc
            if "range" in str(exc).lower():
                return None
            raise DirectError(f"cannot read {archive.name} by range: {exc}") from exc
        except (zipfile.BadZipFile, OSError) as exc:
            raise DirectError(f"cannot open {archive.name}: {exc}") from exc

        entries = _zip_entries(zf, archive.strip_prefix, archive.dest_prefix)
        for info, _relative in entries:
            if info.flag_bits & 0x1:
                raise DirectError(f"zip member is encrypted: {info.filename!r}")

        _install_streamed_zip(
            plan,
            archive,
            dest,
            zf,
            reader,
            parts,
            entries,
            emit=emit,
            cancel=cancel,
            workers=workers,
            pin=pin,
            changed=changed,
            keep=keep,
        )
        return [relative for info, relative in entries if not info.is_dir()]
    except DirectError:
        raise
    except BlockMismatch as exc:
        raise _pin_mismatch_error(archive, exc) from exc
    except (RangeError, zipfile.BadZipFile, OSError, zlib.error) as exc:
        raise DirectError(f"cannot stream {archive.name}: {exc}") from exc
    finally:
        if zf is not None:
            zf.close()
        if reader is not None:
            reader.close()


def _stream_7z_archive(
    plan: Plan,
    archive: Archive,
    dest: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int = 1,
    pin: ArchivePin | None = None,
    changed: threading.Event | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str] | None:
    """Install a 7z by reading it straight off the server (no archive on disk).

    Only the headers are read to list the files. A file that already matches (size and
    CRC-32) is left alone, and a solid block whose files all match is never read, so a
    resumed or updated install decodes only what is missing. The rest is decoded
    from the server, each file verified by its CRC as it is written. Independent solid blocks are
    decoded in parallel (``workers`` of them, each over its own connection): one reader decodes
    at the speed of one core and idles the network while it does (HI3: 22 MB/s on an 88 MB/s line).
    Returns ``None`` when the server cannot serve ranges, so the caller can fall back.
    """
    parts: Sequence[RemoteFile] = archive.parts or (archive.source,)
    headers = dict(parts[0].headers) if parts else {}
    reader: RangeReader | None = None
    say = emitter(emit)
    try:
        try:
            reader = _stream_reader(
                parts, headers, cancel, pin=pin, redirect_allowed=plan.redirect_allowed
            )
        except RangeError as exc:
            if pin is not None:
                raise _pin_needs_ranges(archive, exc) from exc
            return None  # size unknown (HEAD refused) or no ranges: use the normal download
        try:
            entries = sevenz.list_entries(reader)
        except RangeError as exc:
            if pin is not None:
                raise _pin_needs_ranges(archive, exc) from exc
            if "range" in str(exc).lower():
                return None
            raise DirectError(f"cannot read {archive.name} by range: {exc}") from exc
        except sevenz.SevenZipError as exc:
            raise DirectError(f"cannot open {archive.name}: {exc}") from exc

        for entry in entries:
            _safe_destination_path(dest, entry.path, directory=entry.is_dir)
        _refuse_case_pairs((e.path for e in entries if not e.is_dir), dest)  # (#2322)
        wanted: set[str] = set()
        total = 0
        for entry in entries:
            relative = safe_relative_path(entry.path)
            if entry.is_dir:
                _safe_destination_path(dest, relative, directory=True).mkdir(
                    parents=True, exist_ok=True
                )
                continue
            target = dest / relative
            if _keep_installed(target, relative, keep):
                continue
            if entry.size == 0 and not target.is_file():
                wanted.add(entry.path)
                continue
            if not _7z_entry_current(target, entry):
                wanted.add(entry.path)
                total += entry.size
        diskspace.check_space(dest, total)
        if wanted:
            done_bytes = 0

            def progress(done: int, all_: int) -> None:
                nonlocal done_bytes
                done_bytes = done
                if done and changed is not None:
                    changed.set()  # members are being written into the install (#1826)
                download_module._emit_progress(say, "install", done, all_)

            try:
                sevenz.extract(
                    reader,
                    dest,
                    only=wanted.__contains__,
                    cancel=cancel,
                    progress=progress,
                    workers=max(1, min(workers, _MAX_7Z_WORKERS)),
                    open_reader=lambda: _stream_reader(
                parts, headers, cancel, pin=pin, redirect_allowed=plan.redirect_allowed
            ),
                )
            except sevenz.SevenZipError as exc:
                raise DirectError(f"cannot extract {archive.name}: {exc}") from exc
        return [entry.path for entry in entries if not entry.is_dir]
    except DirectError:
        raise
    except BlockMismatch as exc:
        raise _pin_mismatch_error(archive, exc) from exc
    except (RangeError, OSError) as exc:
        raise DirectError(f"cannot stream {archive.name}: {exc}") from exc
    finally:
        if reader is not None:
            reader.close()


def _7z_entry_current(path: Path, entry: sevenz.Entry) -> bool:
    """True when ``path`` is the regular file ``entry`` describes (size and CRC-32)."""
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != entry.size:
            return False
        if entry.crc is None:
            return True
        return int(_crc32_file(path), 16) == (entry.crc & 0xFFFFFFFF)
    except OSError:
        return False


class _SliceRangeFallback(Exception):
    """Ranged slice fetch could not complete cleanly; caller falls back to whole download."""


class _SliceShortRead(Exception):
    """A ranged slice response ended before delivering all requested bytes."""


@dataclass(frozen=True)
class _SliceSpan:
    """One contiguous Range GET covering one or more non-overlapping wanted slices."""

    start: int
    end: int  # exclusive
    members: tuple[tuple[Member, str], ...]


_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.IGNORECASE)
_EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
_EMPTY_CRC32 = "00000000"


def _parse_content_range(header: str) -> tuple[int, int, int | None] | None:
    """Parse ``Content-Range: bytes first-last/total`` into ``(first, last, total)``."""
    match = _CONTENT_RANGE_RE.match(header or "")
    if not match:
        return None
    first = int(match.group(1))
    last = int(match.group(2))
    total_raw = match.group(3)
    total = None if total_raw == "*" else int(total_raw)
    if first > last:
        return None
    if total is not None and last >= total:
        return None
    return first, last, total


def _can_stream_slices(archive: Archive) -> bool:
    """Whether ``archive`` is a single-object slices pack whose members can be Range-verified."""
    return (
        archive.unwrap == ("slices",)
        and not archive.parts
        and archive.pin is None
        and bool(archive.members)
        and archive.source.size is not None
        and archive.source.size > 0
        and all(bool(m.md5 or m.crc32) for m in archive.members)
    )


def _slices_use_range(fetch_bytes: int, pack_size: int) -> bool:
    """Whether Range-fetching ``fetch_bytes`` of ``pack_size`` is worthwhile (#1969)."""
    return pack_size > 0 and fetch_bytes * 100 < pack_size * _SLICE_RANGE_MAX_PERCENT


def _slices_planned_bytes(archive: Archive) -> tuple[int, int] | None:
    """``(download, install)`` byte estimate for a slices pack, counting only ranges when used."""
    if archive.unwrap != ("slices",) or not archive.members:
        return None
    install = int(archive.installed_size or 0) or sum(m.size for m in archive.members)
    pack_size = _archive_size(archive)
    if _is_streamed_archive(archive) and pack_size > 0:
        non_empty = [(m, m.path) for m in archive.members if m.size > 0]
        spans = _coalesce_slice_spans(non_empty, ())
        span_bytes = sum(span.end - span.start for span in spans)
        if _slices_use_range(span_bytes, pack_size):
            return span_bytes, install
    return pack_size, install


def _slice_member_current(
    path: Path, member: Member, cancel: Cancel | None = None
) -> bool:
    """True when ``path`` is a regular file matching ``member``'s size and declared checksums."""
    if cancel is not None:
        cancel.raise_if_cancelled()
    if not (member.md5 or member.crc32):
        return False
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != member.size:
            return False
        algorithms = ("md5",) if member.md5 else ()
        digests, crc, _ = _digest_pass(path, algorithms, bool(member.crc32), cancel)
        if member.md5 and digests["md5"].lower() != member.md5.lower():
            return False
        if member.crc32 and crc != member.crc32.upper():
            return False
        return True
    except OSError:
        return False


def _verify_empty_member(member: Member) -> bool:
    if member.md5 and member.md5.lower() != _EMPTY_MD5:
        return False
    if member.crc32 and member.crc32.upper() != _EMPTY_CRC32:
        return False
    return True


def _coalesce_slice_spans(
    todo: Sequence[tuple[Member, str]], skipped: Sequence[Member]
) -> list[_SliceSpan]:
    """Group sorted wanted slices into contiguous Range spans (#2120).

    Adjacent slices separated by small container headers (<= ``_SLICE_COALESCE_GAP``) merge into
    one request up to ``_SLICE_MAX_SPAN``, but never across a skipped (unchanged) member.
    """
    if not todo:
        return []
    ordered = sorted(todo, key=lambda item: (item[0].offset, item[0].size))
    skipped_ranges = sorted((m.offset, m.offset + m.size) for m in skipped if m.size > 0)
    skip_idx = 0

    def has_skipped_in_gap(gap_start: int, gap_end: int) -> bool:
        nonlocal skip_idx
        while skip_idx < len(skipped_ranges) and skipped_ranges[skip_idx][1] <= gap_start:
            skip_idx += 1
        return skip_idx < len(skipped_ranges) and skipped_ranges[skip_idx][0] < gap_end

    spans: list[_SliceSpan] = []
    cur_start = ordered[0][0].offset
    cur_end = cur_start + ordered[0][0].size
    cur_members: list[tuple[Member, str]] = [ordered[0]]
    for member, relative in ordered[1:]:
        gap = member.offset - cur_end
        next_end = member.offset + member.size
        if (
            0 <= gap <= _SLICE_COALESCE_GAP
            and next_end - cur_start <= _SLICE_MAX_SPAN
            and not has_skipped_in_gap(cur_end, member.offset)
        ):
            cur_members.append((member, relative))
            cur_end = next_end
        else:
            spans.append(_SliceSpan(cur_start, cur_end, tuple(cur_members)))
            cur_start = member.offset
            cur_end = next_end
            cur_members = [(member, relative)]
    spans.append(_SliceSpan(cur_start, cur_end, tuple(cur_members)))
    return spans


def _fetch_slice_span(
    archive: Archive,
    span: _SliceSpan,
    pack_size: int,
    staging: Path,
    *,
    connections: download_module.HttpClientPool,
    redirect_allowed: Callable[[str], bool] | None,
    emit: Emitter | None,
    combined: _CombinedCancel,
    add_progress: Callable[[int], None],
    allow_hash_refetch: bool = True,
) -> None:
    """Fetch one coalesced Range span, verify every member's checksum, and write to staging."""
    urls = _candidate_urls(archive.source)
    base_headers = dict(archive.source.headers)
    expected_len = span.end - span.start
    range_header = f"bytes={span.start}-{span.end - 1}"
    span_reported = 0

    def report(written: int) -> None:
        nonlocal span_reported
        if written > span_reported:
            add_progress(written - span_reported)
            span_reported = written

    def stream_once(url: str) -> list[tuple[Member, str, str]]:
        headers = {**base_headers, "Range": range_header}
        span_written = 0
        mismatched: list[tuple[Member, str, str]] = []
        with connections.open(
            url,
            headers=headers,
            redirect_allowed=redirect_allowed,
            cancel=combined,
        ) as resp:
            if isinstance(resp, download_module.transfer.Response):
                resp.cancel = combined
            if resp.status == 200:
                raise _SliceRangeFallback("server does not support range requests")
            if resp.status != 206:
                raise download_module.HTTPStatusError(
                    f"HTTP {resp.status} for {url}",
                    status=resp.status,
                    retry_after=download_module.parse_retry_after(resp.headers.get("Retry-After")),
                    url=url,
                )
            parsed = _parse_content_range(resp.headers.get("Content-Range", ""))
            if parsed is None:
                raise _SliceRangeFallback("invalid Content-Range")
            first, last, remote_total = parsed
            if first != span.start or last != span.end - 1:
                raise _SliceRangeFallback(
                    f"Content-Range {first}-{last} did not match {span.start}-{span.end - 1}"
                )
            if remote_total is not None and remote_total != pack_size:
                raise _SliceRangeFallback(
                    f"Content-Range total {remote_total} did not match declared size {pack_size}"
                )
            raw_len = resp.headers.get("Content-Length")
            if raw_len is not None:
                try:
                    if int(raw_len.strip()) != expected_len:
                        raise _SliceRangeFallback("Content-Length did not match requested range")
                except ValueError as exc:
                    raise _SliceRangeFallback("invalid Content-Length") from exc

            cursor = span.start
            for member, relative in span.members:
                gap = member.offset - cursor
                while gap > 0:
                    combined.raise_if_cancelled()
                    discard = resp.read(min(_STREAM_CHUNK, gap))
                    if not discard:
                        raise _SliceShortRead(f"short gap read in {archive.name}")
                    gap -= len(discard)
                    cursor += len(discard)
                out = _safe_destination_path(staging, relative, directory=False)
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    dst = open(out, "wb")
                except OSError as exc:
                    raise DirectError(f"cannot write slice {relative!r}: {exc}") from exc
                md5_hasher = hashlib.md5() if member.md5 else None
                crc_value = 0 if member.crc32 else None
                remaining = member.size
                with dst:
                    while remaining > 0:
                        combined.raise_if_cancelled()
                        block = resp.read(min(_STREAM_CHUNK, remaining))
                        if not block:
                            raise _SliceShortRead(f"short read for slice {relative!r}")
                        try:
                            dst.write(block)
                        except OSError as exc:
                            raise DirectError(f"cannot write slice {relative!r}: {exc}") from exc
                        remaining -= len(block)
                        cursor += len(block)
                        span_written += len(block)
                        if md5_hasher is not None:
                            md5_hasher.update(block)
                        if crc_value is not None:
                            crc_value = zlib.crc32(block, crc_value)
                        report(span_written)
                if md5_hasher is not None and md5_hasher.hexdigest().lower() != member.md5.lower():
                    mismatched.append((member, relative, f"md5 mismatch for slice {relative!r}"))
                elif (
                    crc_value is not None
                    and f"{crc_value & 0xFFFFFFFF:08X}" != member.crc32.upper()
                ):
                    mismatched.append((member, relative, f"crc32 mismatch for slice {relative!r}"))
        return mismatched

    last_error: BaseException | None = None
    for index, url in enumerate(urls):
        attempt = 0
        failover = False
        while True:
            combined.raise_if_cancelled()
            try:
                mismatched = stream_once(url)
                if mismatched:
                    if not allow_hash_refetch:
                        raise _SliceRangeFallback(mismatched[0][2])
                    # Refetch each mismatched slice once before falling back (#1969).
                    for bad_member, bad_relative, _reason in mismatched:
                        single = _SliceSpan(
                            bad_member.offset,
                            bad_member.offset + bad_member.size,
                            ((bad_member, bad_relative),),
                        )
                        _fetch_slice_span(
                            archive,
                            single,
                            pack_size,
                            staging,
                            connections=connections,
                            redirect_allowed=redirect_allowed,
                            emit=emit,
                            combined=combined,
                            add_progress=lambda _amount: None,
                            allow_hash_refetch=False,
                        )
                return
            except (Cancelled, DirectError, _SliceRangeFallback):
                raise
            except download_module.RedirectRefused as exc:
                raise DirectError(
                    f"download failed for {archive.source.path}: {exc}"
                ) from download_module.scrub_exception(exc)
            except download_module.HTTPStatusError as exc:
                last_error = exc
                if download_module.transient_status(exc.status):
                    if attempt < _SLICE_RETRIES:
                        delay = download_module.usable_retry_after(exc)
                        if delay is None:
                            delay = _SLICE_BACKOFF * 2**attempt
                        if delay > 0:
                            download_module.wait(delay, combined)
                        download_module.served_host_pause(exc)
                        attempt += 1
                        continue
                    failover = True
                    break
                if exc.status in _FAILOVER_4XX:
                    failover = True
                    break
                raise _SliceRangeFallback(str(exc)) from exc
            except (DownloadError, OSError, http.client.HTTPException, _SliceShortRead) as exc:
                last_error = exc
                if attempt < _SLICE_RETRIES:
                    delay = _SLICE_BACKOFF * 2**attempt
                    if delay > 0:
                        download_module.wait(delay, combined)
                    attempt += 1
                    continue
                failover = True
                break
        if failover and index + 1 < len(urls):
            combined.raise_if_cancelled()
            _log_mirror_switch(archive.source, url, urls[index + 1], emit)
            continue
        break
    raise _SliceRangeFallback(str(last_error or "range request failed")) from last_error


def _stream_slices_archive(
    plan: Plan,
    archive: Archive,
    dest: Path,
    dl_dir: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int = 4,
    changed: threading.Event | None = None,
    pool: download_module.HttpClientPool | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> list[str] | None:
    """Install a ``("slices",)`` pack by Range-downloading only missing/changed members (#2120).

    Every written member is checked against its manifest checksum in staging before merging into
    ``dest``. Returns ``None`` when the server does not support Range requests, returns an
    invalid range/size, or any member checksum fails, so the caller falls back to the whole
    container download without touching ``dest``.
    """
    if cancel is not None:
        cancel.raise_if_cancelled()
    pack_size = archive.source.size
    if pack_size is None or pack_size <= 0:
        return None

    normalised: list[tuple[Member, str, Path]] = []
    seen_paths: set[str] = set()
    for member in archive.members:
        relative = safe_relative_path(member.path)
        if member.offset + member.size > pack_size:
            raise DirectError(
                f"slice {member.path!r} runs past the end of the pack "
                f"({member.offset + member.size} > {pack_size})"
            )
        if relative in seen_paths:
            return None  # ambiguous duplicate member path: fall back to sequential whole extract
        seen_paths.add(relative)
        target = _safe_destination_path(dest, relative, directory=False)
        normalised.append((member, relative, target))
    _refuse_case_pairs((relative for _, relative, _ in normalised), dest)  # (#2322)

    todo: list[tuple[Member, str]] = []
    skipped: list[Member] = []
    for member, relative, target in normalised:
        if _keep_installed(target, relative, keep):
            skipped.append(member)
            continue
        if _slice_member_current(target, member, cancel=cancel):
            skipped.append(member)
            continue
        todo.append((member, relative))

    if not todo:
        return [relative for _, relative, _ in normalised]

    empty_todo = [(m, r) for m, r in todo if m.size == 0]
    fetch_todo = [(m, r) for m, r in todo if m.size > 0]
    for member, _relative in empty_todo:
        if not _verify_empty_member(member):
            return None

    spans = _coalesce_slice_spans(fetch_todo, skipped)
    fetch_bytes = sum(span.end - span.start for span in spans)
    if not _slices_use_range(fetch_bytes, pack_size):
        return None

    total = sum(member.size for member, _ in todo)
    if total:
        diskspace.check_space(dest, total)

    staging = Path(tempfile.mkdtemp(prefix="slices-", dir=dl_dir))
    say = emitter(emit)
    done = 0
    last_emit = 0
    progress_lock = threading.Lock()

    def add_progress(amount: int) -> None:
        nonlocal done, last_emit
        with progress_lock:
            done += amount
            if total and done - last_emit >= _STREAM_CHUNK:
                last_emit = done
                current = done
            else:
                return
        download_module._emit_progress(say, "install", current, total)

    try:
        for _member, relative in empty_todo:
            if cancel is not None:
                cancel.raise_if_cancelled()
            out = _safe_destination_path(staging, relative, directory=False)
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"")
            except OSError as exc:
                raise DirectError(f"cannot write slice {relative!r}: {exc}") from exc

        if spans:
            stop = Cancel()
            combined = _CombinedCancel(cancel, stop)
            own_pool = pool is None
            connections = pool if pool is not None else download_module.HttpClientPool()
            release_thread = None if own_pool else getattr(connections, "release_thread", None)
            worker_count = max(1, min(workers, _MAX_SLICE_WORKERS, len(spans)))

            def run_span(span: _SliceSpan) -> None:
                ok = False
                try:
                    _fetch_slice_span(
                        archive,
                        span,
                        pack_size,
                        staging,
                        connections=connections,
                        redirect_allowed=plan.redirect_allowed,
                        emit=emit,
                        combined=combined,
                        add_progress=add_progress,
                    )
                    ok = True
                finally:
                    if release_thread is not None:
                        release_thread(reuse=ok)

            try:
                if worker_count == 1:
                    for span in spans:
                        run_span(span)
                else:
                    errors: list[BaseException] = []
                    with ThreadPoolExecutor(
                        initializer=download_module.inherit_transfer,
                        initargs=(download_module.current_transfer(),),
                        max_workers=worker_count,
                    ) as executor:
                        futures = [executor.submit(run_span, span) for span in spans]
                        for future in as_completed(futures):
                            try:
                                future.result()
                            except BaseException as exc:
                                errors.append(exc)
                                stop.cancel()
                                for other in futures:
                                    other.cancel()
                    if errors:
                        if cancel is not None and cancel.cancelled:
                            raise Cancelled("sync cancelled")
                        for exc in errors:
                            if isinstance(exc, DirectError):
                                raise exc
                        for exc in errors:
                            if not isinstance(exc, Cancelled | FutureCancelled):
                                raise exc
                        raise next((e for e in errors if isinstance(e, Cancelled)), Cancelled())
            except _SliceRangeFallback as exc:
                log.info(
                    "%s: range slice download fell back to full archive (%s)", archive.name, exc
                )
                return None
            finally:
                if own_pool:
                    connections.close()

        if total:
            download_module._emit_progress(say, "install", total, total)
        if cancel is not None:
            cancel.raise_if_cancelled()
        _merge_tree(staging, dest, changed, keep=keep)
        return [relative for _, relative, _ in normalised]
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _is_streamed_archive(archive: Archive) -> bool:
    whole_sha256 = bool(archive.source.sha256) or any(p.sha256 for p in archive.parts)
    if not archive.stream or whole_sha256:
        return False
    if archive.unwrap in (("7z",), ("zip",)):
        return True
    return _can_stream_slices(archive)


def _archive_remaining_bytes(archive: Archive, dl_dir: Path) -> int:
    """Bytes of ``archive`` still to be downloaded into ``dl_dir`` (refusing symlinks)."""
    try:
        dl_mode = dl_dir.lstat().st_mode
    except FileNotFoundError:
        dl_mode = None
    except OSError as exc:
        raise DirectError(f"cannot inspect {dl_dir.name}: {exc}") from exc
    if dl_mode is not None and stat.S_ISLNK(dl_mode):
        raise DirectError(f"{dl_dir.name} in the install folder is a symlink; remove it and retry")
    items = archive.parts or (archive.source,)
    need = 0
    for rf in items:
        target = _cache_path(dl_dir, rf.path)
        size = int(_transfer_size(rf) or 0)
        if size <= 0:
            continue
        have = 0
        for candidate in (target, Path(f"{target}.part")):
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                have = min(size, info.st_size)
                break
        need += max(0, size - have)
    return need


def _pack_space_needed(archives: Sequence[Archive], dl_dir: Path) -> int:
    """Peak disk room for the packs in flight, including the one being unpacked.

    Up to :data:`_MAX_INFLIGHT_PACKS` archives are in ``.nadare-dl`` at once, and while pack N
    unpacks the extractor writes a second, unpacked copy into a staging folder before merging
    it. The plan does not know that unpacked size, so the pack's own download size stands in
    for it: exact for a stored zip, a floor for a compressed one (SEC F2). Streamed archives
    drain in-flight packs before running, so packs on opposite sides of one never overlap.
    """
    window = max(1, _MAX_INFLIGHT_PACKS)
    peak = 0
    #: ``(bytes still to download, full download size)`` per pack, in plan order.
    run: list[tuple[int, int]] = []

    def finish_run() -> None:
        nonlocal peak
        if not run:
            return
        # Every pack unpacks once, with the packs after it (up to the window) on disk: the last
        # one of a run, and a run of one, unpack alone but still need their staging copy (#1854).
        for start in range(len(run)):
            chunk = run[start : start + window]
            staging = chunk[0][1]
            peak = max(peak, sum(remaining for remaining, _size in chunk) + staging)
        run.clear()

    for archive in archives:
        if _is_streamed_archive(archive):
            finish_run()
        else:
            run.append((_archive_remaining_bytes(archive, dl_dir), _archive_size(archive)))
    finish_run()
    return peak


def _peak_archive_concurrency(archives: Sequence[Archive]) -> int:
    """Peak archive files/parts that may download concurrently across in-flight packs."""
    window = max(1, _MAX_INFLIGHT_PACKS)
    peak = 0
    run: list[int] = []

    def finish_run() -> None:
        nonlocal peak
        if not run:
            return
        if len(run) <= window:
            peak = max(peak, sum(run))
        else:
            for i in range(len(run) - window + 1):
                peak = max(peak, sum(run[i : i + window]))
        run.clear()

    for archive in archives:
        items = max(1, len(archive.parts))
        if _is_streamed_archive(archive):
            finish_run()
            peak = max(peak, items)
        else:
            run.append(items)
    finish_run()
    return peak


def _record_hashes_match(archive: Archive, record: Mapping[str, Any]) -> bool:
    """Whether ``record``'s recorded source hashes agree with ``archive.source``."""
    streamed = record.get("verified") in ("members", "pin")
    for name in ("md5", "sha256", "crc32"):
        expected = getattr(archive.source, name)
        actual = record.get(f"declared_{name}" if streamed else name)
        if expected is None:
            if actual not in (None, ""):
                return False
        elif not isinstance(actual, str) or actual.lower() != expected.lower():
            return False
    return True


def _later_member_owners(
    plan: Plan, archive: Archive, root: Path, *, installing: Sequence[Archive] = ()
) -> dict[str, tuple[int, str]]:
    """Members that packs *later* than ``archive`` in plan order already installed.

    A later pack in ``installing`` is laid down again by this sync, so its receipt is from an
    older build and says nothing about what it ships now (Neon r1, packsec).

    A resumed sync installs only the packs that are missing. If an earlier missing pack ships a
    path that a later pack already installed, the later pack's copy must stay: packs apply in
    plan order, so it is the copy an uninterrupted sync ends with (sim-pack F2). Each entry is
    the recorded ``(size, crc32)`` the installed file must still match.
    """
    try:
        index = next(i for i, item in enumerate(plan.archives) if item is archive)
    except StopIteration:
        return {}
    owners: dict[str, tuple[int, str]] = {}
    reinstalled = {id(item) for item in installing}
    for later in plan.archives[index + 1 :]:
        if id(later) in reinstalled:
            continue
        record_path = root / STATE_DIR / f"{safe_relative_path(later.name)}.done"
        record = _read_done(record_path)
        if record is None or record.get("url") != later.source.url:
            continue
        if record.get("members_truncated"):
            continue
        if not _same_version(record.get("version"), plan.version):
            if not (
                _record_hashes_match(later, record)
                and directslices.matches(later, record, root, hashes=False)
            ):
                continue
        members = record.get("members")
        sizes = record.get("member_sizes")
        crcs = record.get("member_crc32")
        if not (isinstance(members, list) and isinstance(sizes, dict) and isinstance(crcs, dict)):
            continue
        for member in members:
            if not isinstance(member, str):
                continue
            size, crc = sizes.get(member), crcs.get(member)
            if isinstance(size, int) and not isinstance(size, bool) and isinstance(crc, str):
                owners[member] = (size, crc)
    return owners


def _unpack_with_keep(
    archive: Archive,
    source: Path | _JoinedFile,
    dest: Path,
    dl_dir: Path,
    cancel: Cancel | None,
    changed: threading.Event | None,
    keep: Mapping[str, tuple[int, str]] | None,
) -> list[str]:
    """Call :func:`_unwrap` with the later-owner map when there is one."""
    if keep:
        return _unwrap(archive, source, dest, dl_dir, cancel, changed, keep=keep)
    return _unwrap(archive, source, dest, dl_dir, cancel, changed)


def _apply_xdelta_chain(
    archive: Archive,
    dest: Path,
    dl_dir: Path,
    part_paths: Sequence[Path],
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
) -> Path:
    """Apply the archive's patches, in order, to the kept archive they start from (#2116).

    Returns where the checked result is kept. Each hop's output is written to a temporary file
    in ``.nadare-dl`` and checked against the publisher's CRC before it is used as the next
    hop's input, so a damaged base or a bad patch never reaches the install. The kept archive
    itself is only replaced once the whole chain checked out.
    """
    chain = archive.chain
    if chain is None or not part_paths:
        raise DirectError(f"{archive.name}: no patch to apply")
    binary = xdelta.find()
    if binary is None:
        raise DirectError("xdelta3 is not installed, so this update cannot be patched")
    base = _kept_archive_path(dest, chain.base)
    try:
        base_size = base.stat().st_size
    except OSError as exc:
        raise DirectError(f"the archive this update patches is missing ({chain.base})") from exc
    if _crc32_file(base) != chain.base_crc32.upper():
        raise DirectError(f"the archive this update patches is damaged ({chain.base})")
    # The kept archive is the size the result should be; the publisher's ``file_size``
    # describes the outer ``.tied.dat``, which is smaller than the ``.tied`` inside it.
    limit = xdelta.limit_for(base_size)
    say = emitter(emit)
    steps: list[Path] = []
    source = base
    try:
        for number, (hop, expected) in enumerate(zip(part_paths, chain.outputs, strict=True), 1):
            if cancel is not None:
                cancel.raise_if_cancelled()
            step = dl_dir / f"xdelta-{number}.tied"
            steps.append(step)
            say(Event("step", f"Applying update patch {number} of {len(part_paths)}"))
            try:
                xdelta.apply(binary, source, hop, step, limit=limit, cancel=cancel)
            except xdelta.XdeltaError as exc:
                # A patch the decoder refuses is a reason to download the whole archive, not
                # to fail the update: sync() runs the plan's fallback for a DirectError.
                raise DirectError(f"{archive.name}: {exc}") from exc
            if _crc32_file(step) != expected.upper():
                raise DirectError(f"the patched archive does not match ({hop.name})")
            if source is not base:
                _remove_cache_file(source)  # the step it was made from is no longer needed
            source = step
        return _keep_archive(dest, archive.keep_as or chain.base, source)
    finally:
        for step in steps:
            _remove_cache_file(step)


def _local_raw_archive(
    archive: Archive, dest: Path, *, cancel: Cancel | None = None
) -> Path | None:
    """An existing raw copy at ``dest / dest_prefix / source.path`` matching size & md5 (#2265).

    Older releases kept GFL2 ``.gf`` packs raw in ``AssetBundles_Windows/`` instead of unpacking
    them. Reusing a verified raw copy unpacks it locally without fetching it from the CDN again.
    """
    if not archive.dest_prefix or archive.parts or archive.chain is not None or archive.stream:
        return None
    if archive.source.size is None or not archive.source.md5:
        return None
    rel = safe_relative_path(archive.dest_prefix + archive.source.path)
    probe = dest
    for part in PurePosixPath(rel).parts:
        probe = probe / part
        try:
            mode = probe.lstat().st_mode
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return None
    if not _verify_remote(probe, archive.source, hashes=True, cancel=cancel):
        return None
    return probe


def _unpack_downloaded_archive(
    plan: Plan,
    archive: Archive,
    dest: Path,
    dl_dir: Path,
    source_path: Path,
    part_paths: list[Path],
    cache_paths: list[Path],
    pin: ArchivePin | None,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    changed: threading.Event | None,
    keep: Mapping[str, tuple[int, str]] | None = None,
    local_raw: Path | None = None,
) -> None:
    # A link planted under .nadare-dl after the download must not send the unpack outside
    # the install either (SEC F3).
    for cached in (source_path, *part_paths):
        _refuse_cache_symlinks(cached, dl_dir)
    if local_raw is not None and local_raw.is_symlink():
        raise DirectError(
            f"{local_raw.name} in the install folder is a symlink; remove it and retry"
        )
    try:
        if archive.chain is not None:
            produced = _apply_xdelta_chain(
                archive, dest, dl_dir, part_paths, emit=emit, cancel=cancel
            )
            _say_unpacking(archive, emit)
            members = _unpack_with_keep(
                replace(archive, unwrap=archive.unwrap[1:], chain=None),
                produced,
                dest,
                dl_dir,
                cancel,
                changed,
                keep,
            )
        elif archive.parts:
            joined = _JoinedFile(part_paths)
            try:
                _say_unpacking(archive, emit)
                members = _unpack_with_keep(
                    archive, joined, dest, dl_dir, cancel, changed, keep
                )
            finally:
                joined.close()
        else:
            _say_unpacking(archive, emit)
            members = _unpack_with_keep(
                archive, source_path, dest, dl_dir, cancel, changed, keep
            )
        for path in cache_paths + part_paths:
            _remove_cache_file(path)
        _write_done(plan, archive, dest, members, pin=pin)
        if local_raw is not None:
            with contextlib.suppress(OSError):
                if not local_raw.is_symlink():
                    local_raw.unlink()
    except (DirectError, zipfile.BadZipFile, ValueError) as exc:
        # The extractors wrap a local write error (a full disk) or a blocked install path in
        # DirectError; that leaves the verified archive intact, so keep it for the next sync.
        if _archive_at_fault(exc):
            # A corrupt archive: drop it so the next sync fetches a fresh copy.
            for path in cache_paths + part_paths:
                _remove_cache_file(path)
        raise


def _sync_archive(
    plan: Plan,
    archive: Archive,
    dest: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int = 4,
    changed: threading.Event | None = None,
    pool: download_module.HttpClientPool | None = None,
    keep: Mapping[str, tuple[int, str]] | None = None,
) -> None:
    _check_work_dirs(dest)
    dl_dir = dest / DL_DIR
    dl_dir.mkdir(parents=True, exist_ok=True)
    source_path = _cache_path(dl_dir, archive.source.path)
    part_paths = [_cache_path(dl_dir, part.path) for part in archive.parts]
    cache_paths = [] if archive.parts else [source_path]

    # A whole-archive sha256 cannot be computed from ranged reads, and a streamed
    # install must not record the index hash as if it had checked it. Fall through
    # to the normal download-then-unpack path, which verifies the whole archive.
    whole_sha256 = bool(archive.source.sha256) or any(p.sha256 for p in archive.parts)
    pin = _pin_for(archive)
    if archive.stream and not whole_sha256 and archive.unwrap == ("7z",):
        members = _stream_7z_archive(
            plan,
            archive,
            dest,
            emit=emit,
            cancel=cancel,
            workers=workers,
            pin=pin,
            changed=changed,
            keep=keep,
        )
        if members is not None:
            try:
                _write_done(plan, archive, dest, members, verified_hashes=False, pin=pin)
            finally:
                _cleanup_stream_dir(dest)
            return
    if archive.stream and not whole_sha256 and archive.unwrap == ("zip",):
        if (
            _stream_zip_archive(
                plan,
                archive,
                dest,
                emit=emit,
                cancel=cancel,
                workers=workers,
                pin=pin,
                changed=changed,
                keep=keep,
            )
            is not None
        ):
            return
    if archive.stream and not whole_sha256 and pin is None and _can_stream_slices(archive):
        members = _stream_slices_archive(
            plan,
            archive,
            dest,
            dl_dir,
            emit=emit,
            cancel=cancel,
            workers=workers,
            changed=changed,
            pool=pool,
            keep=keep,
        )
        if members is not None:
            _write_done(plan, archive, dest, members, verified_hashes=False)
            with contextlib.suppress(OSError):
                dl_dir.rmdir()
            return

    local_raw: Path | None = None
    try:
        if archive.chain is not None:
            # The kept archive, one step and its successor are on disk together while the
            # chain runs, so a patched update needs room for two results and the patches
            # themselves (#2116). The kept archive is that result's size; the publisher's
            # ``file_size`` is the smaller outer ``.tied.dat``.
            try:
                result_size = _kept_archive_path(dest, archive.chain.base).stat().st_size
            except (OSError, DirectError):
                result_size = archive.installed_size or archive.source.size or 0
            if result_size:
                diskspace.check_space(dest, 2 * result_size + _archive_size(archive))
        if archive.parts:
            stop = Cancel()
            combined = _CombinedCancel(cancel, stop)
            overall = _OverallProgress(archive.parts, emit)
            own_pool = pool is None
            connections = pool if pool is not None else download_module.HttpClientPool()
            release_thread = None if own_pool else getattr(connections, "release_thread", None)

            def fetch_part(item):
                index, part, part_path = item
                ok = False
                try:
                    combined.raise_if_cancelled()
                    _download_remote(
                        part,
                        part_path,
                        emit=overall.sink(part),
                        cancel=combined,
                        pool=connections,
                        redirect_allowed=plan.redirect_allowed,
                    )
                    if pin is not None:
                        _verify_pinned_file(archive, pin.parts[index], part_path, pin)
                    overall.finished(part)
                    ok = True
                finally:
                    if release_thread is not None:
                        release_thread(reuse=ok)

            executor = ThreadPoolExecutor(
                initializer=download_module.inherit_transfer,
                initargs=(download_module.current_transfer(),),
                max_workers=max(1, min(workers, MAX_WORKERS)),
            )
            futures: list[Any] = []
            try:
                futures = [
                    executor.submit(fetch_part, (i, part, path))
                    for i, (part, path) in enumerate(
                        zip(archive.parts, part_paths, strict=True)
                    )
                ]
                pending = set(futures)
                poll_timeout = 0.05 if cancel is not None else None
                while pending:
                    combined.raise_if_cancelled()
                    done_set, pending = wait_futures(
                        pending, timeout=poll_timeout, return_when=FIRST_COMPLETED
                    )
                    if done_set:
                        for future in futures:
                            if future in done_set:
                                future.result()
            except BaseException:
                stop.cancel()
                for future in futures:
                    future.cancel()
                if own_pool:
                    # Close sockets before waiting on workers so a stalled read wakes at once.
                    connections.close()
                raise
            finally:
                executor.shutdown(wait=True)
                if own_pool:
                    connections.close()
            overall.flush()
            if archive.chain is None:
                # The parts are one archive cut up, so the whole's hashes cover them (#1126).
                _hash_parts(part_paths, archive.source, archive.name, cancel=cancel)
        else:
            local_raw = _local_raw_archive(archive, dest, cancel=cancel)
            if local_raw is not None:
                source_path = local_raw
                cache_paths = []
                if pin is not None:
                    _verify_pinned_file(archive, pin.parts[0], source_path, pin)
            else:
                if archive.unwrap == ("hdiff-delta",) and archive.installed_size > 0:
                    # Disk peak is old + new + patch; old is already on disk, so free space
                    # must cover the staged new tree plus any remaining patch bytes.
                    have = source_path.stat().st_size if source_path.is_file() else 0
                    patch_need = max(0, (archive.source.size or 0) - have)
                    diskspace.check_space(dest, archive.installed_size + patch_need)
                release_thread = None if pool is None else getattr(pool, "release_thread", None)
                ok = False
                try:
                    _download_remote(
                        archive.source,
                        source_path,
                        emit=emit,
                        cancel=cancel,
                        pool=pool,
                        redirect_allowed=plan.redirect_allowed,
                    )
                    if pin is not None:
                        _verify_pinned_file(archive, pin.parts[0], source_path, pin)
                    ok = True
                finally:
                    if release_thread is not None:
                        release_thread(reuse=ok)
        _unpack_downloaded_archive(
            plan,
            archive,
            dest,
            dl_dir,
            source_path,
            part_paths,
            cache_paths,
            pin,
            emit=emit,
            cancel=cancel,
            changed=changed,
            keep=keep,
            local_raw=local_raw,
        )
    except (DirectError, zipfile.BadZipFile, ValueError) as exc:
        if _archive_at_fault(exc):
            for path in cache_paths + part_paths:
                _remove_cache_file(path)
        raise
    except BaseException:
        # Cancelled, a full disk or any other interruption: keep the verified
        # archive (and any .part) so a later sync can resume instead of refetching.
        raise


@dataclass
class _PackSlot:
    index: int
    archive: Archive
    verified: bool = False
    streamed: bool = False
    error: BaseException | None = None
    dl_dir: Path | None = None
    source_path: Path | None = None
    part_paths: list[Path] = field(default_factory=list)
    cache_paths: list[Path] = field(default_factory=list)
    pin: ArchivePin | None = None
    local_raw: Path | None = None


def _sync_archives(
    plan: Plan,
    missing_archives: Sequence[Archive],
    root: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int,
    changed: threading.Event | None,
) -> int:
    """Install ``missing_archives`` with a 2-pack download/unpack pipeline (#1817).

    Pack N+1 downloads on a shared keep-alive pool and worker pool while pack N finishes its
    tail, verifies and unpacks. At most :data:`_MAX_INFLIGHT_PACKS` packs occupy ``.nadare-dl``
    at once, and unpacking runs strictly in plan order on the calling thread.
    """
    if not missing_archives:
        return 0
    if cancel is not None:
        cancel.raise_if_cancelled()

    say = emitter(emit)
    if len(missing_archives) == 1:
        archive = missing_archives[0]
        pack_progress = _PackProgress(missing_archives, emit)
        say(Event("step", f"installing pack 1 of 1: {archive.name}"))
        _sync_archive(
            plan,
            archive,
            root,
            emit=pack_progress.sink(0),
            cancel=cancel,
            workers=workers,
            changed=changed,
            keep=_later_member_owners(plan, archive, root, installing=missing_archives),
        )
        return 1

    _check_work_dirs(root)
    needed = _pack_space_needed(missing_archives, root / DL_DIR)
    if needed:
        diskspace.check_space(root, needed)

    pack_progress = _PackProgress(missing_archives, emit)
    stop = Cancel()
    combined = _CombinedCancel(cancel, stop)
    slots = [_PackSlot(index, archive) for index, archive in enumerate(missing_archives)]
    state_cond = threading.Condition()
    in_flight = 0
    first_dl_error: list[BaseException] = []
    submitted_futures: list[Any] = []
    max_workers = max(1, min(workers, MAX_WORKERS))
    connections = download_module.HttpClientPool()

    def record_dl_error(slot: _PackSlot | None, exc: BaseException) -> None:
        with state_cond:
            if slot is not None and slot.error is None:
                slot.error = exc
            if not isinstance(exc, Cancelled | FutureCancelled) and not first_dl_error:
                first_dl_error.append(exc)
            stop.cancel()
            for fut in submitted_futures:
                fut.cancel()
            state_cond.notify_all()

    def download_single(slot: _PackSlot) -> None:
        assert slot.source_path is not None
        try:
            combined.raise_if_cancelled()
            local_raw = _local_raw_archive(slot.archive, root, cancel=combined)
            if local_raw is not None:
                slot.source_path = local_raw
                slot.cache_paths = []
                slot.local_raw = local_raw
            else:
                _download_remote(
                    slot.archive.source,
                    slot.source_path,
                    emit=pack_progress.sink(slot.index),
                    cancel=combined,
                    pool=connections,
                    redirect_allowed=plan.redirect_allowed,
                )
            if slot.pin is not None:
                _verify_pinned_file(slot.archive, slot.pin.parts[0], slot.source_path, slot.pin)
            combined.raise_if_cancelled()
            pack_progress.finished(slot.index)
            with state_cond:
                combined.raise_if_cancelled()
                slot.verified = True
                state_cond.notify_all()
        except BaseException as exc:
            if isinstance(exc, DirectError | zipfile.BadZipFile | ValueError):
                if not _caused_by_oserror(exc):
                    for path in slot.cache_paths:
                        _remove_cache_file(path)
            record_dl_error(slot, exc)

    def download_part(
        slot: _PackSlot,
        part_idx: int,
        part: RemoteFile,
        part_path: Path,
        overall: _OverallProgress,
        remaining: list[int],
        part_lock: threading.Lock,
    ) -> None:
        try:
            combined.raise_if_cancelled()
            _download_remote(
                part,
                part_path,
                emit=overall.sink(part),
                cancel=combined,
                pool=connections,
                redirect_allowed=plan.redirect_allowed,
            )
            if slot.pin is not None:
                try:
                    _verify_pinned_file(slot.archive, slot.pin.parts[part_idx], part_path, slot.pin)
                except DirectError:
                    _remove_cache_file(part_path)
                    raise
            combined.raise_if_cancelled()
            overall.finished(part)
            with part_lock:
                remaining[0] -= 1
                is_last = remaining[0] == 0
            if is_last:
                overall.flush()
                combined.raise_if_cancelled()
                try:
                    if slot.archive.chain is None:
                        _hash_parts(
                            slot.part_paths,
                            slot.archive.source,
                            slot.archive.name,
                            cancel=combined,
                        )
                        # A chain's parts are checked one by one as it applies them (#2116).
                except DirectError:
                    for path in slot.part_paths:
                        _remove_cache_file(path)
                    raise
                combined.raise_if_cancelled()
                pack_progress.finished(slot.index)
                with state_cond:
                    combined.raise_if_cancelled()
                    slot.verified = True
                    state_cond.notify_all()
        except BaseException as exc:
            record_dl_error(slot, exc)

    def feed(dl_pool: ThreadPoolExecutor) -> None:
        nonlocal in_flight
        current_slot: _PackSlot | None = None
        try:
            for slot in slots:
                current_slot = slot
                streamed = _is_streamed_archive(slot.archive)
                with state_cond:
                    limit = 0 if streamed else _MAX_INFLIGHT_PACKS - 1
                    while in_flight > limit and not combined.cancelled:
                        state_cond.wait(timeout=0.05)
                    if combined.cancelled:
                        return
                    in_flight += 1
                    if streamed:
                        slot.streamed = True
                        state_cond.notify_all()
                        while in_flight > 0 and not combined.cancelled:
                            state_cond.wait(timeout=0.05)
                        continue

                _check_work_dirs(root)
                dl_dir = root / DL_DIR
                dl_dir.mkdir(parents=True, exist_ok=True)
                slot.dl_dir = dl_dir
                slot.source_path = _cache_path(dl_dir, slot.archive.source.path)
                slot.part_paths = [_cache_path(dl_dir, p.path) for p in slot.archive.parts]
                slot.cache_paths = [] if slot.archive.parts else [slot.source_path]
                slot.pin = _pin_for(slot.archive)

                if slot.archive.parts:
                    overall = _OverallProgress(slot.archive.parts, pack_progress.sink(slot.index))
                    remaining = [len(slot.archive.parts)]
                    part_lock = threading.Lock()
                    with state_cond:
                        if combined.cancelled:
                            return
                        for part_idx, (part, part_path) in enumerate(
                            zip(slot.archive.parts, slot.part_paths, strict=True)
                        ):
                            submitted_futures.append(
                                dl_pool.submit(
                                    download_part,
                                    slot,
                                    part_idx,
                                    part,
                                    part_path,
                                    overall,
                                    remaining,
                                    part_lock,
                                )
                            )
                else:
                    with state_cond:
                        if combined.cancelled:
                            return
                        submitted_futures.append(dl_pool.submit(download_single, slot))
        except BaseException as exc:
            record_dl_error(current_slot, exc)
        finally:
            with state_cond:
                state_cond.notify_all()

    unpack_error: BaseException | None = None
    downloaded = 0
    dl_pool = ThreadPoolExecutor(
        initializer=download_module.inherit_transfer,
        initargs=(download_module.current_transfer(),),
        max_workers=max_workers,
    )
    try:
        feeder = threading.Thread(
            target=feed, args=(dl_pool,), name="nadare-pack-feeder", daemon=True
        )
        feeder.start()
        try:
            for number, slot in enumerate(slots, 1):
                archive = slot.archive
                if cancel is not None:
                    cancel.raise_if_cancelled()
                with state_cond:
                    emit_step = slot.error is None and not stop.cancelled
                if emit_step:
                    say(
                        Event(
                            "step",
                            f"installing pack {number} of {len(slots)}: {archive.name}",
                        )
                    )
                pack_progress.set_foreground(slot.index)
                while True:
                    with state_cond:
                        if (
                            slot.verified
                            or slot.streamed
                            or slot.error is not None
                            or combined.cancelled
                        ):
                            slot_error = slot.error
                            is_verified = slot.verified
                            is_streamed = slot.streamed
                            break
                        state_cond.wait(timeout=0.05)
                if cancel is not None and cancel.cancelled:
                    stop.cancel()
                    with state_cond:
                        for fut in submitted_futures:
                            fut.cancel()
                        state_cond.notify_all()
                    cancel.raise_if_cancelled()
                if slot_error is not None:
                    raise slot_error
                if stop.cancelled:
                    break
                if not (is_verified or is_streamed):
                    break
                if is_streamed:
                    _sync_archive(
                        plan,
                        archive,
                        root,
                        emit=pack_progress.sink(slot.index),
                        cancel=cancel,
                        workers=workers,
                        changed=changed,
                        pool=connections,
                        keep=_later_member_owners(plan, archive, root, installing=missing_archives),
                    )
                else:
                    assert slot.dl_dir is not None and slot.source_path is not None
                    _unpack_downloaded_archive(
                        plan,
                        archive,
                        root,
                        slot.dl_dir,
                        slot.source_path,
                        slot.part_paths,
                        slot.cache_paths,
                        slot.pin,
                        emit=emit,
                        cancel=cancel,
                        changed=changed,
                        keep=_later_member_owners(plan, archive, root, installing=missing_archives),
                        local_raw=slot.local_raw,
                    )
                downloaded += 1
                with state_cond:
                    in_flight -= 1
                    state_cond.notify_all()
        except BaseException as exc:
            unpack_error = exc
            stop.cancel()
            with state_cond:
                for fut in submitted_futures:
                    fut.cancel()
                state_cond.notify_all()
        finally:
            stop.cancel()
            with state_cond:
                state_cond.notify_all()
            feeder.join()
            # Close the sockets before waiting for the workers: a worker blocked in a
            # stalled response read only wakes when its socket is shut down (Neon 2).
            connections.close()
    finally:
        dl_pool.shutdown(wait=True)

    if unpack_error is not None:
        if (
            isinstance(unpack_error, Cancelled | FutureCancelled)
            and not (cancel is not None and cancel.cancelled)
            and first_dl_error
        ):
            raise first_dl_error[0]
        raise unpack_error
    if first_dl_error:
        raise first_dl_error[0]
    if cancel is not None:
        cancel.raise_if_cancelled()
    return downloaded


def _say_unpacking(archive: Archive, emit: Emitter | None) -> None:
    """Tell the user a downloaded pack is being unpacked: with the bar full and no word, the
    tens of seconds a large pack takes read as a finished install."""
    name = PurePosixPath(archive.source.path).name or archive.name
    emitter(emit)(Event("step", f"Unpacking {name}…"))


_UNWRAPS = frozenset({("zip",), ("zip", "zip"), ("7z",), ("slices",), ("hdiff",), ("hdiff-delta",)})


def _is_https_or_loopback(url: Any) -> bool:
    """Production Sophon URLs must be https; the test server is loopback http."""
    if not isinstance(url, str):
        return False
    if url.startswith("https://"):
        return True
    return url.startswith(("http://127.0.0.1:", "http://localhost:"))


_RANGE_PIECE = re.compile(r"(?P<part>.+\.part)(?:-\d+(?:\.done)?|\.ranges\.json)")


def _range_piece_part(name: str) -> str | None:
    """The ``.part`` a range-download piece belongs to (``x.part-3``, ``x.part-3.done``,
    ``x.part.ranges.json``), or None for any other name (#1833)."""
    match = _RANGE_PIECE.fullmatch(name)
    return match["part"] if match else None


def _remove_stale_parts(root: Path, keep: set[str], managed: set[str]) -> None:
    """Best-effort removal of abandoned ``*.part`` files Nadare itself staged in ``root``,
    and the pieces of a range download of one (#1833).

    Only these go: anything inside the download cache, a ``*.nadare-new.part`` or a packed
    file's compressed copy (``*.nadare-gz`` and its ``.part``; names only Nadare uses), and the
    ``.part`` of a file the plan manages. Any other ``*.part`` may be an archive member or the
    user's own file, so it stays.
    """
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            if name.endswith(PACKED_SUFFIX):
                with contextlib.suppress(OSError):
                    (Path(dirpath) / name).unlink()
                continue
            part_name = _range_piece_part(name) or name
            if not part_name.endswith(".part"):
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            part_rel = (Path(dirpath) / part_name).relative_to(root).as_posix()
            if rel in keep or part_rel in keep:
                continue
            staged = part_rel[: -len(".part")]
            ours = (
                rel.startswith(DL_DIR + "/")
                or staged.endswith((".nadare-new", PACKED_SUFFIX))
                or staged in managed
            )
            if not ours:
                continue
            try:
                path.unlink()
            except OSError:
                pass


def _check_cache_path_clash(first: str, second: str) -> None:
    """Refuse two declared archive cache paths that would share files in ``.nadare-dl``.

    :func:`download` derives ``<path>.part`` and range pieces ``<path>.part-N`` /
    ``<path>.part-N.done`` / ``<path>.part.ranges.json`` from a cache path; a replacement
    download stages ``<path>.nadare-new`` and a packed download stages ``<path>.nadare-gz``,
    each with the same ``.part`` derivatives. A declared path equal to any of another pack's
    derived names would share the transfer with it (SEC F1, Neon 1, #1854 item 5). A path that
    needs another pack's file or derived file as a folder cannot coexist with it either.
    """
    if first == second:
        raise DirectError(f"duplicate archive cache path in plan: {first!r}")
    for path, other in ((first, second), (second, first)):
        if path in (other + ".nadare-new", other + PACKED_SUFFIX):
            raise DirectError(
                f"archive cache paths in the plan clash: {path!r} is the partial or "
                f"temporary file of {other!r}"
            )
        for base in (other, other + ".nadare-new", other + PACKED_SUFFIX):
            if path == base + ".part":
                raise DirectError(
                    f"archive cache paths in the plan clash: {path!r} is the partial or "
                    f"temporary file of {other!r}"
                )
            if path.startswith((base + ".part-", base + ".part.")):
                raise DirectError(
                    f"archive cache paths in the plan clash: {path!r} is a piece of the "
                    f"download of {other!r}"
                )
            if path.startswith((base + "/", base + ".part/")):
                raise DirectError(
                    f"archive cache paths in the plan clash: {other!r} needs a file where "
                    f"{path!r} needs a folder"
                )


def _validate_plan(plan: Plan) -> None:
    seen: set[str] = set()
    for rf in plan.files:
        normalised = safe_relative_path(rf.path)
        if normalised in seen:
            raise DirectError(f"duplicate path in plan: {normalised!r}")
        seen.add(normalised)
        if rf.packed is not None and rf.packed.codec not in PACKED_CODECS:
            raise DirectError(f"unsupported packing for {rf.path}: {rf.packed.codec!r}")
    seen_archive_paths: set[str] = set()
    declared_cache_paths: list[str] = []
    #: An archive's receipt is ``<name>.done``: two archives with one name would each find
    #: the other's record and be fetched again on every sync (#2015, audit 11-30 P02 F9).
    #: Exact match: names that differ only in case install apart on a case-sensitive folder.
    seen_archive_names: set[str] = set()
    for archive in plan.archives:
        record_key = safe_relative_path(archive.name)
        if record_key in seen_archive_names:
            raise DirectError(f"duplicate archive name in plan: {archive.name!r}")
        seen_archive_names.add(record_key)
        if archive.unwrap not in _UNWRAPS and not (
            archive.unwrap[:1] == ("xdelta",) and archive.unwrap[1:] in _UNWRAPS
        ):
            raise DirectError(f"unsupported archive unwrap for {archive.name}: {archive.unwrap!r}")
        if archive.chain is None:
            if archive.unwrap[:1] == ("xdelta",):
                raise DirectError(f"{archive.name}: the patches to apply are missing")
        else:
            if archive.unwrap[:1] != ("xdelta",):
                raise DirectError(f"{archive.name}: publisher patches need the xdelta unwrap")
            if not archive.parts:
                raise DirectError(f"{archive.name}: a patch chain has no patches")
            if not archive.keep_as:
                raise DirectError(f"{archive.name}: a patch chain does not say where it keeps")
            if len(archive.chain.outputs) != len(archive.parts):
                raise DirectError(f"{archive.name}: one result CRC per patch is needed")
            _kept_relative(archive.chain.base)
        if archive.keep_as:
            _kept_relative(archive.keep_as)
        safe_relative_path(archive.name)
        safe_relative_path(archive.source.path)
        for item in archive.parts or (archive.source,):
            normalised = safe_relative_path(item.path)
            if normalised in seen_archive_paths:
                raise DirectError(f"duplicate archive cache path in plan: {normalised!r}")
            for other in declared_cache_paths:
                _check_cache_path_clash(normalised, other)
            first = normalised.split("/", 1)[0]
            if first == "stream" or first.startswith(_STAGING_PREFIXES):
                raise DirectError(
                    f"archive cache path {normalised!r} uses a name Nadare keeps for its own "
                    "downloads"
                )
            seen_archive_paths.add(normalised)
            declared_cache_paths.append(normalised)
        if archive.unwrap == ("slices",):
            if not archive.members:
                raise DirectError(f"slices archive {archive.name!r} has no members")
            for member in archive.members:
                safe_relative_path(member.path)
                if member.offset < 0:
                    raise DirectError(f"slice {member.path!r} has a negative offset")
                if member.size < 0:
                    raise DirectError(f"slice {member.path!r} has a negative size")
        elif archive.members:
            raise DirectError(
                f"archive {archive.name!r} has members but is not a slices archive"
            )
        if archive.strip_prefix:
            if archive.unwrap not in (("zip",), ("zip", "zip")):
                raise DirectError(
                    f"strip_prefix is only supported for zip archives: {archive.name!r}"
                )
            safe_relative_path(archive.strip_prefix.rstrip("/"))
        if archive.dest_prefix:
            if archive.unwrap not in (("zip",), ("zip", "zip")):
                raise DirectError(
                    f"dest_prefix is only supported for zip archives: {archive.name!r}"
                )
            safe_relative_path(archive.dest_prefix.rstrip("/"))
    if plan.redirect_allowed is not None:
        if plan.sophon:
            raise DirectError("a redirect allow-list cannot be applied to Sophon packages")
    for relative in plan.remove_paths:
        safe_relative_path(relative)
    for pkg in plan.sophon:
        safe_relative_path(pkg.name)
        for label, url in (("manifest", pkg.manifest_url), ("chunk", pkg.chunk_url)):
            if not _is_https_or_loopback(url):
                raise DirectError(f"sophon {label} URL is not https: {url!r}")


def require_https(url: Any, what: str = "URL") -> str:
    """``url`` when it is an https URL with a host; else :class:`DirectError` (#1455 R4-7).

    The one check every publisher source uses for the URLs it is handed."""
    if isinstance(url, str) and url:
        parts = urlsplit(url)
        if parts.scheme.lower() == "https" and parts.netloc:
            return url
    raise DirectError(f"{what} is not an https URL: {url!r}")


#: A version name that may name a folder or file: one plain name, never a path (#2229).
_PLAIN_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,31}")


def plain_version_name(value: object) -> bool:
    """Whether ``value`` is a version name that is safe to use as one path component."""
    return isinstance(value, str) and bool(_PLAIN_VERSION.fullmatch(value))


def safe_relative_path(path: str) -> str:
    """Return ``path`` normalised, or raise :class:`DirectError` for an absolute,
    empty, ``..``-containing or backslash-escaping path."""
    try:
        return paths.check_relative(path, paths.DIRECT_PATHS)
    except paths.PathProblem as exc:
        if exc.code == "not-string" or exc.code == "empty":
            message = "path must not be empty"
        elif exc.code == "backslash":
            message = f"path must not contain a backslash: {path!r}"
        elif exc.code == "absolute":
            message = f"path must be relative: {path!r}"
        elif exc.code == "dotdot":
            message = f"path must not contain '..': {path!r}"
        elif exc.code == "empty-normalised":
            message = f"path is empty after normalisation: {path!r}"
        elif exc.code == "nul":
            message = f"path must not contain a NUL: {path!r}"
        elif exc.code == "nadare-owned":
            message = f"path is inside a Nadare-owned folder: {path!r}"
        else:
            message = f"unsafe path: {path!r}"
        raise DirectError(message) from None


def plan_missing(
    plan: Plan,
    dest: Path | str,
    *,
    verify: bool = True,
    check_workers: int | None = None,
    cancel: Cancel | None = None,
    progress: Callable[[int, int], None] | None = None,
    byte_progress: Callable[[int, int], None] | None = None,
    trusted: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[RemoteFile], list[Archive]]:
    """What :func:`sync` would still fetch: files that are absent or whose size/hash
    differ, and archives with no ``.done`` record for this plan's version.

    ``verify=False`` compares sizes only: right after a sync that already hashed every file.
    ``trusted`` is an optional ``{safe_path: {size, md5|crc64}}`` record from a complete prior
    sync: a file whose manifest size and hash(es) equal the record and whose size on disk matches
    skips hashing (#2281).
    File checks run in bounded batches; the returned missing-file list keeps plan order.
    ``progress(checked, total)`` is called now and then while files are checked, and once
    at the end. ``byte_progress(checked_bytes, total_bytes)`` is the same, weighted by the
    files' manifest sizes, for a bar that does not stall on one large file (#2281).
    """
    root = Path(dest)
    workers = min(
        max(1, _PLAN_CHECK_MAX_WORKERS if check_workers is None else check_workers),
        _PLAN_CHECK_MAX_WORKERS,
        len(plan.files) or 1,
    )

    def needs_download(rf: RemoteFile) -> bool:
        safe = safe_relative_path(rf.path)
        trust = bool(verify and trusted and _trusted_matches(rf, trusted.get(safe)))
        return not _verify_remote(root / safe, rf, hashes=(verify and not trust), cancel=cancel)

    total = len(plan.files)
    total_bytes = sum(max(0, rf.size or 0) for rf in plan.files)
    checked_bytes = 0
    last_report = float("-inf")

    def report(checked: int, done: Sequence[RemoteFile]) -> None:
        nonlocal last_report, checked_bytes
        checked_bytes += sum(max(0, rf.size or 0) for rf in done)
        if progress is None and byte_progress is None:
            return
        now = time.monotonic()
        if checked >= total or now - last_report >= _CHECK_PROGRESS_INTERVAL:
            last_report = now
            if progress is not None:
                progress(checked, total)
            if byte_progress is not None:
                byte_progress(checked_bytes, total_bytes)

    files: list[RemoteFile] = []
    if workers == 1:
        for index, rf in enumerate(plan.files, 1):
            if needs_download(rf):
                files.append(rf)
            report(index, (rf,))
    else:
        # Executor.map preserves input order but eagerly submits its inputs in
        # Python 3.12. Submit only one capped batch at a time to bound queued
        # futures and each worker's live file/hash state.
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="nadare-plan-missing"
        ) as pool:
            for offset in range(0, len(plan.files), workers):
                batch = plan.files[offset : offset + workers]
                results = pool.map(needs_download, batch)
                files.extend(rf for rf, missing in zip(batch, results, strict=False) if missing)
                report(offset + len(batch), batch)
    archives = [
        archive
        for archive in plan.archives
        if not _archive_done(plan, archive, root, hashes=verify)
    ]
    return files, archives


def _archive_record_for_game(plan: Plan, root: Path) -> bool:
    """Whether an earlier archive install of this game left a ``.done`` record."""
    state = root / STATE_DIR
    try:
        candidates = sorted(state.rglob("*.done"))
    except OSError:
        return False
    for record_path in candidates:
        record = _read_done(record_path)
        if record is None:
            continue
        game = record.get("game")
        if game == plan.game_tag:
            return True
        if game is None and record_path.relative_to(state).as_posix().startswith(
            f"{plan.game_tag}-"
        ):
            return True
    return False


def exclude_sophon_paths(plan: Plan, excluded: Iterable[str]) -> Plan:
    """``plan`` with ``excluded`` never fetched from any of its Sophon packages (#1959).

    The manifest still lists them. The sync keeps a file that is present and never creates
    one that is not, so the game's own deleted content stays deleted.
    """
    paths = frozenset(excluded)
    if not paths or not plan.sophon:
        return plan
    return replace(
        plan,
        sophon=tuple(
            replace(package, exclude=package.exclude | paths) for package in plan.sophon
        ),
    )


def sophon_missing(plan: Plan, dest: Path | str) -> list[sophon.SophonPackage]:
    """Sophon packages with no ``.done`` marker for their manifest id.

    An install an earlier release made from an archive has an archive record but no Sophon
    markers. Its files are verified chunk by chunk by the next sync, not reported missing. That
    excuse ends once Sophon has run for the game (any marker exists): the archive record stays on
    disk for good and must not hide a package that is really missing later.
    """
    root = Path(dest)
    missing = [pkg for pkg in plan.sophon if not sophon.is_done(pkg, root)]
    never_synced = len(missing) == len(plan.sophon) and not any(
        (root / STATE_DIR).glob("sophon-*.done")
    )
    if missing and never_synced and _archive_record_for_game(plan, root):
        return []
    return missing


def default_workers(file_count: int) -> int:
    """How many parallel downloads a plan of ``file_count`` loose files deserves.

    A handful of huge files fills the line with a few connections; tens of thousands of small
    ones are latency-bound per connection and need many (Punishing: Gray Raven: 6 workers
    gave 6 MB/s, 32 gave 65-80 MB/s). Capped at 32: 64 gained nothing on a fast line.
    """
    if file_count <= 200:
        return 6
    if file_count <= 2000:
        return 16
    return 32


#: Parallel chunk fetches for a Sophon plan: 100k small requests are latency-bound, like loose
#: files.
_SOPHON_WORKERS = 24


_MD5_HEX = frozenset("0123456789abcdefABCDEF")


def cached_file(cache: Path | str, rf: RemoteFile) -> Path:
    """Where a predownload keeps ``rf``: ``cache/files/<md5>``."""
    md5 = str(rf.md5 or "")
    if len(md5) != 32 or any(char not in _MD5_HEX for char in md5):
        raise DirectError(f"{rf.path} has no md5 to cache it by")
    return Path(cache) / "files" / md5.lower()


def _cached_regular(cache: Path | str, rf: RemoteFile) -> Path | None:
    """The cache path when it is a regular file, never following a planted link."""
    try:
        path = cached_file(cache, rf)
        info = os.lstat(path)
    except (OSError, DirectError):
        return None
    return path if stat.S_ISREG(info.st_mode) else None


def _loose_space_needed(
    missing: Sequence[RemoteFile], root: Path, chunk_cache: Path | None, *, workers: int
) -> int:
    """Bytes the loose-file phase of a sync adds to the disk at its peak (#2281).

    A new file needs what its ``.part`` does not hold yet; a replaced file needs only its
    growth, but keeps the old copy until the new one is in place, so the largest ``workers``
    replacements are counted whole as well, and so is the largest ``workers`` ranged joins'
    extra span (:func:`download.join_room`). A predownloaded file moves out of the cache and
    needs nothing.
    """
    needed = 0
    replaced: list[int] = []
    joins: list[int] = []
    for rf in missing:
        size = max(0, rf.size or 0)
        if not size or (chunk_cache is not None and _cached_regular(chunk_cache, rf) is not None):
            continue
        joins.append(download_module.join_room(rf.url, size))
        target = root / safe_relative_path(rf.path)
        try:
            old = os.lstat(target)
        except OSError:
            old = None
        if old is not None and stat.S_ISREG(old.st_mode):
            needed += max(0, size - old.st_size)
            replaced.append(size)
            continue
        try:
            have = min(size, target.with_name(target.name + ".part").stat().st_size)
        except OSError:
            have = 0
        needed += size - have
    replaced.sort(reverse=True)
    joins.sort(reverse=True)
    return needed + sum(replaced[: max(1, workers)]) + sum(joins[: max(1, workers)])


def _take_cached_file(cached: Path, target: Path) -> None:
    """Move a verified cached file into place, copying when the cache is on another filesystem."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(cached, target)
    except OSError:
        temporary = target.with_name(target.name + ".nadare-cache")
        try:
            shutil.copyfile(cached, temporary)
            os.replace(temporary, target)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def predownload(
    plan: Plan,
    dest: Path | str,
    cache: Path | str,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    workers: int = 4,
    files: Sequence[RemoteFile] | None = None,
) -> dict[str, int]:
    """Fetch what ``plan`` needs ahead of its release into ``cache``.

    One cache folder holds every Sophon package of the plan. A file plan keeps each file at
    ``cache/files/<md5>``. The installed game is only read; the update that follows takes
    verified files from this cache before the network.
    """
    cache_dir = Path(cache)
    if plan.sophon:
        root = Path(dest).expanduser()
        downloaded = 0
        for pkg in plan.sophon:
            try:
                downloaded += sophon.predownload_package(
                    pkg, root, cache_dir, emit=emit, cancel=cancel, workers=workers
                )
            except sophon.SophonError as exc:
                raise DirectError(str(exc)) from exc
        return {"bytes": downloaded, "packages": len(plan.sophon)}

    if files is None and not plan.files and not plan.archives:
        raise DirectError("this game's download cannot be fetched ahead")
    selected = list(files) if files is not None else plan_missing(plan, dest)[0]
    for rf in selected:  # refuse the whole plan before writing anything
        cached_file(cache_dir, rf)
    (cache_dir / "files").mkdir(parents=True, exist_ok=True)
    stop = Cancel()
    combined = _CombinedCancel(cancel, stop)
    overall = _OverallProgress(selected, emit)

    def fetch(rf: RemoteFile) -> int:
        combined.raise_if_cancelled()
        target = cached_file(cache_dir, rf)
        cached = _cached_regular(cache_dir, rf)
        if cached is not None and _verify_remote(cached, rf, cancel=combined):
            overall.finished(rf)
            return 0
        _download_remote(
            rf,
            target,
            emit=overall.sink(rf),
            cancel=combined,
            redirect_allowed=plan.redirect_allowed,
        )
        overall.finished(rf)
        return int(rf.size or target.stat().st_size)

    downloaded = 0
    first_error: BaseException | None = None
    max_workers = max(1, min(workers, MAX_WORKERS))
    if selected:
        try:
            with ThreadPoolExecutor(
                initializer=download_module.inherit_transfer,
                initargs=(download_module.current_transfer(),),
                max_workers=max_workers,
            ) as pool:
                futures = [pool.submit(fetch, rf) for rf in selected]
                for future in as_completed(futures):
                    try:
                        downloaded += future.result()
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
                            stop.cancel()
                            for other in futures:
                                other.cancel()
        finally:
            if first_error is None:
                overall.flush()
    if first_error is not None:
        raise first_error
    # Replace, never follow, a link planted at the record's path (as for the install marker, #964).
    atomicfile.write(
        cache_dir / "ready.json", json.dumps({"version": plan.version, "files": len(selected)})
    )
    return {"bytes": downloaded, "files": len(selected)}


def predownload_ready(plan: Plan, cache: Path | str) -> bool:
    """True when ``cache`` holds everything ``plan`` recorded as ready."""
    cache_dir = Path(cache)
    if plan.sophon:
        return all(sophon.predownload_ready(pkg, cache_dir) for pkg in plan.sophon)
    path = cache_dir / "ready.json"
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("version") == plan.version



def worker_cap(plan: Plan, value: Any = None) -> int:
    """A profile limits the plan default; historically it replaced it."""
    default = plan_workers(plan)
    try:
        return min(default, max(1, min(32, int(value)))) if value not in (None, "") else default
    except (TypeError, ValueError, OverflowError):
        return default


def plan_workers(plan: Plan) -> int:
    """The default number of parallel downloads for ``plan``.

    A source whose CDN caps each connection can ask for more with ``extra["workers"]`` (Snowbreak,
    #1611); a bad hint is ignored, a big one capped at :data:`MAX_WORKERS`.
    """
    if plan.sophon:
        return _SOPHON_WORKERS
    hint = plan.extra.get("workers") if isinstance(plan.extra, Mapping) else None
    if isinstance(hint, int) and not isinstance(hint, bool) and hint > 0:
        return min(hint, MAX_WORKERS)
    return default_workers(len(plan.files))


def _install_lock(install_dir: Path) -> Iterator[None]:
    """Refuse to run two direct syncs into one install tree (they share ``.part`` files)."""
    return installlock.hold(
        install_dir,
        DirectError,
        f"another install or update is already running for {install_dir}",
        busy=InstallBusy,
    )


def install_lock(install_dir: Path | str) -> Iterator[None]:
    """The lock :func:`sync` takes, for a caller that must hold it over more than the sync
    (CZN: the plan check, the sync and its version marker, #1557). Such a caller passes
    ``lock=False`` to :func:`sync`. :class:`InstallBusy` when another sync holds it."""
    return _install_lock(Path(install_dir).expanduser())


def _read_done(record_path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _record_host(url: object) -> str | None:
    """The lowercased host of a URL, or None when it is missing or cannot be parsed."""
    if not isinstance(url, str):
        return None
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _plan_archive_hosts(plan: Plan) -> set[str]:
    hosts: set[str] = set()
    for archive in plan.archives:
        for remote in (archive.source, *archive.parts):
            host = _record_host(remote.url)
            if host:
                hosts.add(host)
    return hosts


def _superseded_records(plan: Plan, root: Path) -> list[Path]:
    """Records of earlier versions of a slotted archive of ``plan`` (renamed every version).

    A record with the same slot and another name is one. A record whose ``game`` names another
    game is never one. When ``plan`` lists the whole install (``prune_files``), every other
    record of its game is one, slotted or not, even when the new version has no archive at all
    (NTE/ToF: a version may ship a Pak's files loose, #1824). Otherwise a record without a slot
    (written before its archive had one) counts only when ``plan`` has a single archive: then
    every other archive record in that game's folder can only be an older version of it, while
    beside several archives it may be DLC. A record written before records named their game
    has no ``game``; it also needs a URL from a host the plan downloads from.
    """
    slots = {archive.slot for archive in plan.archives if archive.slot and not archive.additive}
    if not slots and not plan.prune_files:
        return []
    current = {safe_relative_path(archive.name) + ".done" for archive in plan.archives}
    state = root / STATE_DIR
    try:
        candidates = sorted(state.rglob("*.done"))
    except OSError:
        return []
    legacy_hosts = _plan_archive_hosts(plan)
    old: list[Path] = []
    for record_path in candidates:
        if record_path.relative_to(state).as_posix() in current:
            continue
        record = _read_done(record_path)
        if record is None:
            continue
        game = record.get("game")
        if game is not None and game != plan.game_tag:
            continue
        slot = record.get("slot")
        if not (
            plan.prune_files
            or (isinstance(slot, str) and slot in slots)
            or (slot is None and len(plan.archives) == 1)
        ):
            continue
        if game is None and _record_host(record.get("url")) not in legacy_hosts:
            continue
        old.append(record_path)
    return old


def _record_order(record_path: Path, record: Mapping[str, Any]) -> tuple[int, int, int, str]:
    """When a receipt was applied: its recorded sequence, else base before additive.

    Older receipts have no ``sequence``: order them base first, then by modification time
    (``lstat``: never follow a link planted at a receipt path) and finally by name.
    """
    sequence = record.get("sequence")
    if isinstance(sequence, int) and not isinstance(sequence, bool):
        return (1, sequence, 0, record_path.name)
    try:
        modified = record_path.lstat().st_mtime_ns
    except OSError:
        modified = 0
    return (0, 1 if record.get("additive") is True else 0, modified, record_path.name)


def _recorded_members(plan: Plan, root: Path) -> dict[str, dict[str, Any]]:
    """What the archives of ``plan`` owned before this sync: ``{path: {"size", "crc32"}}``.

    Earlier versions of a renamed archive count too (``_superseded_records``). Only a complete
    inventory counts (a truncated or partial one cannot say what is gone)."""
    owned: dict[str, dict[str, Any]] = {}
    paths = [root / STATE_DIR / f"{safe_relative_path(a.name)}.done" for a in plan.archives]
    records = []
    for record_path in [*_superseded_records(plan, root), *paths]:
        record = _read_done(record_path)
        if record is not None:
            records.append((_record_order(record_path, record), record))
    # Deltas overwrite base files: the last applied receipt owns their current checksums.
    for _, record in sorted(records, key=lambda item: item[0]):
        if record.get("members_truncated"):
            continue
        members, sizes, crcs = (
            record.get("members"),
            record.get("member_sizes"),
            record.get("member_crc32"),
        )
        if not (isinstance(members, list) and isinstance(sizes, dict) and isinstance(crcs, dict)):
            continue
        for member in members:
            if isinstance(member, str) and member in sizes and member in crcs:
                owned[member] = {"size": sizes[member], "crc32": crcs[member]}
    return owned


_FILE_LEDGER_LIMIT = 64 << 20


def _file_ledger_path(plan: Plan, root: Path) -> Path:
    name = f"files-{plan.game_tag}.json"
    if "/" in name or "\\" in name or name.startswith("."):
        raise DirectError(f"unsafe game tag for a file ledger: {plan.game_tag!r}")
    return root / STATE_DIR / name


def _read_file_ledger(plan: Plan, root: Path) -> dict[str, dict[str, Any]]:
    """The files the last successful sync of ``plan``'s game installed: ``{path: {size, md5}}``.

    Empty when absent, a link, too big, damaged or another game's: nothing is then removed."""
    try:
        fd = os.open(_file_ledger_path(plan, root), os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, DirectError):
        return {}
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return {}
            raw = handle.read(_FILE_LEDGER_LIMIT + 1)
        if len(raw) > _FILE_LEDGER_LIMIT:
            return {}
        payload = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("game") != plan.game_tag:
        return {}
    files = payload.get("files")
    return _usable_ledger_entries(files) if isinstance(files, dict) else {}


def _usable_ledger_entries(files: Mapping[Any, Any]) -> dict[str, dict[str, Any]]:
    """The entries of a ledger (or a caller's seed) that name a safe path, a size and an md5."""
    usable: dict[str, dict[str, Any]] = {}
    for path, entry in files.items():
        if not isinstance(path, str) or not isinstance(entry, dict):
            continue
        size, md5 = entry.get("size"), entry.get("md5")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            continue
        if not isinstance(md5, str) or len(md5) != 32:
            continue
        try:
            path = safe_relative_path(path)
        except DirectError:
            continue
        if path.split("/", 1)[0] in (STATE_DIR, DL_DIR):
            continue
        usable[path] = {"size": size, "md5": md5.lower()}
    return usable


_CRC32_TEXT = re.compile(r"[0-9A-Fa-f]{1,8}")


def _pending_prune_path(plan: Plan, root: Path) -> Path:
    name = f"prune-pending-{plan.game_tag}.json"
    if "/" in name or "\\" in name:
        raise DirectError(f"unsafe game tag for a prune list: {plan.game_tag!r}")
    return root / STATE_DIR / name


def _read_pending_prune(plan: Plan, root: Path) -> dict[str, dict[str, Any]]:
    """What the archives and ledger owned when a sync of this game that never finished began.

    Fixed-name archives (R1999 package-00..19) replace their record as each one finishes, so
    after a stop only this still says what the older version owned (#1829). Entries keep their
    own check (``crc32`` or ``md5`` and ``size``); anything unreadable counts as nothing.
    """
    try:
        fd = os.open(_pending_prune_path(plan, root), os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, DirectError):
        return {}
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return {}
            raw = handle.read(_FILE_LEDGER_LIMIT + 1)
        if len(raw) > _FILE_LEDGER_LIMIT:
            return {}
        payload = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("game") != plan.game_tag:
        return {}
    files = payload.get("files")
    if not isinstance(files, dict):
        return {}
    usable = _usable_ledger_entries(
        {p: e for p, e in files.items() if isinstance(e, dict) and "md5" in e}
    )
    for path, entry in files.items():
        if not isinstance(path, str) or not isinstance(entry, dict) or "md5" in entry:
            continue
        size, crc = entry.get("size"), entry.get("crc32")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            continue
        if not (isinstance(crc, str) and _CRC32_TEXT.fullmatch(crc)):
            continue  # records keep CRC-32 as hex text
        try:
            safe = safe_relative_path(path)
        except DirectError:
            continue
        if safe.split("/", 1)[0] in (STATE_DIR, DL_DIR):
            continue
        usable[safe] = {"size": size, "crc32": crc}
    return usable


def _write_pending_prune(plan: Plan, root: Path, owned: Mapping[str, Any]) -> None:
    """Keep ``owned`` until a sync of this game completes (#1829); nothing to keep, no file."""
    if not owned:
        return
    try:
        if not root.is_dir():
            return  # a first install: there is nothing it could have dropped
        _write_record(_pending_prune_path(plan, root), {"game": plan.game_tag, "files": owned})
    except (OSError, DirectError):
        log.debug("could not keep the pending prune list", exc_info=True)


def _clear_pending_prune(plan: Plan, root: Path) -> None:
    try:
        _pending_prune_path(plan, root).unlink(missing_ok=True)
    except (OSError, DirectError):
        log.debug("could not remove the pending prune list", exc_info=True)


def _write_file_ledger(plan: Plan, root: Path) -> None:
    files = {
        safe_relative_path(rf.path): {"size": rf.size, "md5": rf.md5.lower()}
        for rf in plan.files
        if rf.md5 and rf.size is not None
    }
    try:
        _write_record(
            _file_ledger_path(plan, root),
            {"game": plan.game_tag, "version": str(plan.version), "files": files},
        )
    except (OSError, DirectError) as exc:
        log.debug("%s: could not record the installed files: %s", plan.game_tag, exc)


def _dropped_loose_files(
    plan: Plan,
    root: Path,
    keep: Iterable[str] = (),
    seed: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Ledger entries ``plan`` (and ``keep``) no longer lists; a case-only rename is no drop.

    Without a ledger, ``seed`` (the caller's own record of the previous version) stands in."""
    if not plan.prune_files:
        return {}
    current = {safe_relative_path(rf.path).lower() for rf in plan.files}
    current.update(name.lower() for name in keep)
    current.update(name.lower() for name in plan.keep_paths)
    before = _read_file_ledger(plan, root)
    if not before and seed:
        before = _usable_ledger_entries(seed)
    return {p: e for p, e in before.items() if p.lower() not in current}


def prune_dropped_files(
    plan: Plan,
    root: Path | str,
    *,
    keep: Iterable[str] = (),
    seed: Mapping[str, Mapping[str, Any]] | None = None,
) -> int:
    """For an updater that synced only part of ``plan`` (#1825, CZN): remove the files the
    previous version installed that ``plan`` no longer lists, then record ``plan`` as installed.

    Call it only after the update succeeded, holding the install lock. ``plan`` is the whole
    version (every file it ships); ``keep`` names paths the updater never manages and so must
    never remove. The same guards as a full sync apply. Returns how many files were removed.
    """
    root = Path(root)
    plan = replace(plan, prune_files=True)
    removed = _prune_dropped_members(plan, root, _dropped_loose_files(plan, root, keep, seed))
    _write_file_ledger(plan, root)
    return removed


def _remove_plan_paths(plan: Plan, root: Path) -> int:
    """Delete the paths a plan lists (a delta's delete list, #1970); return how many went.

    Each path goes through the install path guard, so it can only name a file inside the
    install. A missing path is skipped, and a folder or a link the user put there is kept.
    A guard or filesystem error fails the sync, so a delta can fall back to its full plan.
    """
    removed = 0
    for relative in plan.remove_paths:
        path = _safe_destination_path(root, relative)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DirectError(f"cannot remove {relative!r}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            path.unlink()
        except OSError as exc:
            raise DirectError(f"cannot remove {relative!r}: {exc}") from exc
        removed += 1
    return removed


def _prune_dropped_members(
    plan: Plan,
    root: Path,
    before: Mapping[str, Mapping[str, Any]],
    superseded: Sequence[Path] = (),
) -> int:
    """Delete files a previous version of an archive installed that no version now owns.

    Runs only after a whole sync succeeded. A file goes only when it is a plain file (never a
    link), still the size and CRC-32 the old record gave (the user did not change it), and
    nothing owns it any more: not a loose file of ``plan``, not any ``.done`` record
    (another archive or DLC), not a Sophon ledger. Folders are never removed. ``superseded``
    records (earlier versions of an archive that was just replaced) own nothing any more; they
    are removed after the prune.
    """
    if not before:
        return 0
    owned = {safe_relative_path(rf.path) for rf in plan.files}
    owned_lower = {path.lower() for path in owned}
    state = root / STATE_DIR
    try:
        # An archive name may hold folders (its record is then in a sub-folder): the glob must
        # reach it, or that archive's own files look unowned and are deleted.
        records = sorted(state.rglob("*.done"))
    except OSError:
        return 0
    gone = {Path(p) for p in superseded}
    for record_path in records:
        if record_path in gone:
            continue
        record = _read_done(record_path)
        if record is None or record.get("members_truncated"):
            return 0  # cannot tell what is owned: remove nothing
        members = record.get("members")
        if isinstance(members, list):
            owned.update(m for m in members if isinstance(m, str))
    for ledger in state.glob("sophon-*.files"):
        try:
            owned.update(line for line in ledger.read_text(encoding="utf-8").splitlines() if line)
        except (OSError, UnicodeError):
            return 0
    try:
        own_ledger: Path | None = _file_ledger_path(plan, root)
    except DirectError:
        own_ledger = None
    for ledger in state.glob("files-*.json"):
        if ledger == own_ledger:
            continue  # this plan's previous ledger is what ``before`` came from
        try:
            payload = json.loads(ledger.read_bytes())
            listed = payload["files"]
        except (OSError, ValueError, TypeError, KeyError):
            return 0  # cannot tell what another install owns: remove nothing
        if not isinstance(listed, dict):
            return 0
        owned.update(path for path in listed if isinstance(path, str))
        owned_lower.update(path.lower() for path in listed if isinstance(path, str))
    removed = 0
    for member, old in before.items():
        if member in owned or ("md5" in old and member.lower() in owned_lower):
            continue
        try:
            path = _safe_destination_path(root, safe_relative_path(member))
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != old["size"]:
                continue
            if "md5" in old:  # a loose file's ledger entry (#1825)
                if _md5_file(path) != old["md5"]:
                    continue
            elif _crc32_file(path) != str(old["crc32"]).upper():
                continue
            path.unlink()
            removed += 1
        except (OSError, DirectError):
            continue
    for record_path in gone:
        for stale in (record_path, _member_list_path(record_path)):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    return removed


def _clear_type_blockers(
    plan: Plan, root: Path, before: Mapping[str, Mapping[str, Any]]
) -> None:
    """Clear an old file or folder that stands where this version puts the other type (#2017).

    v1's file ``data/x.bin`` blocks v2's ``data/x.bin/inner`` (and v1's folder blocks v2's file
    of that name). The prune that would remove it runs only after every write, so without this
    every Update and Repair failed. Only what :func:`_prune_dropped_members` itself would remove
    goes, and a folder only when every file in it does; anything else is still refused.
    """
    if not before:
        return
    blockers: dict[str, Mapping[str, Any]] = {}
    folders: list[Path] = []
    for rf in plan.files:
        relative = safe_relative_path(rf.path)
        parts = relative.split("/")
        for index in range(1, len(parts)):
            ancestor = "/".join(parts[:index])
            if ancestor in before:
                blockers[ancestor] = before[ancestor]
        folder = root / relative
        if folder.is_symlink() or not folder.is_dir():
            continue
        under = {m: old for m, old in before.items() if m.startswith(relative + "/")}
        try:
            present = {
                (Path(top) / name).relative_to(root).as_posix()
                for top, _dirs, names in os.walk(folder)
                for name in names
            }
        except (OSError, ValueError):
            continue
        if present and present <= under.keys():
            blockers.update({m: under[m] for m in present})
            folders.append(folder)
    if not blockers:
        return
    _prune_dropped_members(plan, root, blockers)
    for folder in folders:
        for top, _dirs, _names in os.walk(folder, topdown=False):
            try:
                os.rmdir(top)  # only empty folders go; a file left in one keeps it
            except OSError:
                pass


def sync(
    plan: Plan,
    dest: Path | str,
    *,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
    workers: int = 4,
    check_workers: int | None = None,
    verify: bool = True,
    changed: threading.Event | None = None,
    chunk_cache: Path | None = None,
    lock: bool = True,
    trusted: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, int]:
    """Install ``plan`` into ``dest``. Returns ``{"downloaded": n, "skipped": m}``
    counting files plus archives. Idempotent: a second run fetches nothing.

    ``verify=False`` compares sizes only where a caller just wrote every file from an archive
    (the md5 pass is Verify's job). ``changed`` is set as soon as a file in ``dest`` was replaced
    or an archive started to unpack, so a caller whose sync fails can tell an untouched install
    from a half-updated one (replacements are per file, there is no rollback). ``lock=False`` only
    for a caller that already holds :func:`install_lock` for ``dest``."""
    root = Path(dest).expanduser()
    if root.exists() and not root.is_dir():
        raise DirectError(f"install path is not a folder: {root}")
    with (
        download_module.transfer.measure(workers, emit),
        _install_lock(root) if lock else contextlib.nullcontext(),
    ):
        measurement = download_module.current_transfer()

        def run(active: Plan) -> dict[str, int]:
            concurrent_files = max(
                len(active.files), _peak_archive_concurrency(active.archives)
            )
            measurement.range_workers = max(
                1, min(workers, MAX_WORKERS) // max(1, min(concurrent_files, workers))
            )
            return _sync(
                active,
                root,
                emit=emit,
                cancel=cancel,
                workers=workers,
                check_workers=check_workers,
                verify=verify,
                changed=changed,
                chunk_cache=chunk_cache,
                trusted=trusted,
            )

        # A fresh install's folder may not exist yet: its nearest existing parent is probed.
        probe_at = root
        while not probe_at.is_dir() and probe_at != probe_at.parent:
            probe_at = probe_at.parent
        _refuse_case_pairs((safe_relative_path(rf.path) for rf in plan.files), probe_at)
        try:
            _validate_plan(plan)
            return run(plan)
        except DirectError:
            # A delta's own failure is not the update's (Mongil, #1970): the publisher's
            # whole package is the fallback. Cancellation is not a DirectError and never
            # reaches this.
            fallback = plan.fallback
            if fallback is None:
                raise
            emitter(emit)(
                Event(
                    "step",
                    "The update's smaller download did not work; downloading the whole game "
                    "instead",
                )
            )
            _validate_plan(fallback)
            return run(fallback)


def _sophon_steps(packages: Sequence[sophon.SophonPackage]) -> list[str]:
    """One step line per package: what it is, which part of a split voice pack, and where
    in the whole install (#2196). The package's own name goes in the event's data."""
    labels = [sophon.describe(pkg) for pkg in packages]
    counts = {label: labels.count(label) for label in labels}
    seen: dict[str, int] = {}
    lines = []
    for index, label in enumerate(labels):
        seen[label] = seen.get(label, 0) + 1
        text = f"Installing {label}"
        if counts[label] > 1:
            text += f", part {seen[label]} of {counts[label]}"
        if len(labels) > 1:
            text += f" ({index + 1} of {len(labels)})"
        lines.append(text)
    return lines


def _sophon_overview(packages: Sequence[sophon.SophonPackage]) -> str:
    """ "Installing the game files, then English voices (2 GiB)": said once, so the voice
    packs are not a surprise second bar (#2196). Empty with one kind of package."""
    sizes: dict[str, int] = {}
    for pkg in packages:
        label = sophon.describe(pkg)
        sizes[label] = sizes.get(label, 0) + max(0, int(pkg.size or 0))
    if len(sizes) < 2:
        return ""
    parts = [
        f"{label} ({diskspace.human_size(size)})" if size else label
        for label, size in sizes.items()
    ]
    return f"Installing {parts[0]}, then {', '.join(parts[1:])}"


class _SophonProgress:
    """Turns each package's own progress into one bar across every package (#2196).

    A package's planned size is the publisher's figure until its own progress names the
    manifest's total, which then replaces it. Done is every earlier package plus this one's.
    """

    def __init__(self, packages: Sequence[sophon.SophonPackage], say: Emitter) -> None:
        self._sizes = [max(0, int(pkg.size or 0)) for pkg in packages]
        self._say = say

    def emitter(self, index: int) -> Emitter:
        def emit(event: Event) -> None:
            data = event.data or {}
            done, total = data.get("done"), data.get("total")
            if event.kind != "progress" or not isinstance(done, int) or not isinstance(total, int):
                self._say(event)
                return
            if total > 0:
                self._sizes[index] = total
            overall_total = sum(self._sizes)
            overall_done = min(overall_total, sum(self._sizes[:index]) + done)
            stage = str(data.get("stage") or "install")
            sizes = (
                f"{diskspace.human_size(overall_done)} / {diskspace.human_size(overall_total)}"
            )
            self._say(
                Event(
                    "progress",
                    f"{stage}: {sizes}",
                    progress=(overall_done / overall_total) if overall_total > 0 else None,
                    data={
                        **data,
                        "done": overall_done,
                        "total": overall_total,
                        "part": index + 1,
                        "parts": len(self._sizes),
                        "package_done": done,
                        "package_total": total,
                    },
                )
            )

        return emit


def _sync(
    plan: Plan,
    root: Path,
    *,
    emit: Emitter | None,
    cancel: Cancel | None,
    workers: int,
    check_workers: int | None = None,
    verify: bool = True,
    changed: threading.Event | None = None,
    chunk_cache: Path | None = None,
    trusted: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, int]:
    say = emitter(emit)
    if cancel is not None:
        cancel.raise_if_cancelled()
    _sweep_stale_staging(root)
    superseded = _superseded_records(plan, root)
    # Loose ledger first: an archive record that also lists a path has the final say. What a
    # stopped earlier sync saw comes first of all: since then a finished archive's record may
    # already be the new version's (#1829).
    owned_before = {
        **_read_pending_prune(plan, root),
        **_dropped_loose_files(plan, root),
        **_recorded_members(plan, root),
    }
    _write_pending_prune(plan, root, owned_before)
    _clear_type_blockers(plan, root, owned_before)

    def checking(done: int, total: int) -> None:
        # A step, not "progress": the bar and its consumers mean download progress.
        say(Event("step", f"Checking the files already on disk: {done:,} of {total:,}"))

    missing_files, missing_archives = plan_missing(
        plan,
        root,
        verify=verify,
        check_workers=check_workers,
        cancel=cancel,
        progress=checking,
        trusted=trusted,
    )
    downloaded = 0
    fetched_bytes = 0
    stop = Cancel()
    combined = _CombinedCancel(cancel, stop)

    if missing_files:
        max_workers = max(1, min(workers, MAX_WORKERS))
        # The whole update, not only each file: a large patch must not stop halfway on a full
        # disk (#2281). Packs are checked by their own phase (_pack_space_needed).
        diskspace.check_space(
            root,
            _loose_space_needed(missing_files, root, chunk_cache, workers=max_workers),
        )
        # Only files that do not exist yet need a file entry; a changed one is renamed over.
        diskspace.check_files(
            root,
            sum(
                1
                for rf in missing_files
                if not os.path.lexists(root / safe_relative_path(rf.path))
            ),
        )

        # One keep-alive connection (and one DNS lookup) per worker thread and host, not per
        # file: tens of thousands of lookups a minute trip a resolver's rate limit (#767).
        connections = download_module.HttpClientPool()

        overall = _OverallProgress(missing_files, emit)
        overall.count_parts(missing_files, root)

        def fetch(rf: RemoteFile) -> None:
            combined.raise_if_cancelled()
            target = _safe_destination_path(root, rf.path, directory=False)
            if chunk_cache is not None:
                cached = _cached_regular(chunk_cache, rf)
                if cached is not None and _verify_remote(cached, rf, cancel=combined):
                    _take_cached_file(cached, target)
                    if changed is not None:
                        changed.set()
                    overall.from_cache(rf)
                    return
            _download_remote(
                rf,
                target,
                emit=overall.sink(rf),
                cancel=combined,
                pool=connections,
                redirect_allowed=plan.redirect_allowed,
            )
            if changed is not None:
                changed.set()
            overall.finished(rf)

        # The largest files first: a multi-GB file started last would be the slow tail (#2281).
        queue = sorted(missing_files, key=lambda rf: _transfer_size(rf) or 0, reverse=True)
        first_error: BaseException | None = None
        try:
            with (
                overall.repeating(),
                ThreadPoolExecutor(
                    initializer=download_module.inherit_transfer,
                    initargs=(download_module.current_transfer(),),
                    max_workers=max_workers,
                ) as pool,
            ):
                futures = [pool.submit(fetch, rf) for rf in queue]
                for future in as_completed(futures):
                    try:
                        future.result()
                        downloaded += 1
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
                            stop.cancel()
                            # Once only: every queued file then ends here as cancelled, and
                            # walking all futures for each of them is quadratic (#562).
                            for other in futures:
                                other.cancel()
        finally:
            connections.close()
        if first_error is not None:
            raise first_error
        overall.flush()
        fetched_bytes += overall.fetched

    if missing_files and missing_archives:
        # The loose files may have been most of the bytes (NTE: 89 GB, then 7 packs); say that
        # more follows, so the pack downloads do not read as a surprise (#1612).
        size = sum(a.source.size or 0 for a in missing_archives)
        packs = f"{len(missing_archives)} pack{'s' if len(missing_archives) != 1 else ''}"
        total = f" ({diskspace.human_size(size)})" if size else ""
        say(Event("step", f"Second pass: {packs}{total}"))
    if missing_archives:
        # Count what really crossed the wire for the packs: a verified archive reused from
        # .nadare-dl after a stop fetches nothing (#1830, sim-pack F1). The transfer meter
        # already sums every body byte read, so snapshot it around the pack phase.
        measurement = download_module.current_transfer()
        fetched_before = getattr(measurement, "bytes", 0)
        downloaded += _sync_archives(
            plan,
            missing_archives,
            root,
            emit=emit,
            cancel=cancel,
            workers=workers,
            changed=changed,
        )
        fetched_bytes += max(0, getattr(measurement, "bytes", 0) - fetched_before)

    sophon_steps = _sophon_steps(plan.sophon)
    overview = _sophon_overview(plan.sophon)
    if overview:
        say(Event("step", overview))
    overall = _SophonProgress(plan.sophon, say) if len(plan.sophon) > 1 else None
    for index, pkg in enumerate(plan.sophon):
        if cancel is not None:
            cancel.raise_if_cancelled()
        # After the first package the bar goes on: the Downloads page keeps its figures (#2196).
        step_data = {"sophon": pkg.name, "same_bar": overall is not None and index > 0}
        say(Event("step", sophon_steps[index], data=step_data))
        try:
            fetched_bytes += sophon.sync_package(
                pkg,
                root,
                emit=overall.emitter(index) if overall is not None else emit,
                cancel=cancel,
                workers=workers,
                chunk_cache=chunk_cache,
                changed=changed,
            ) or 0
        except sophon.SophonError as exc:
            raise DirectError(str(exc)) from exc
        downloaded += 1
    if plan.retire_sophon:
        retired = sophon.retire_packages(
            root, plan.retire_sophon, {pkg.name for pkg in plan.sophon}
        )
        for name in retired:
            say(Event("step", f"removed {name}"))

    _remove_plan_paths(plan, root)

    keep_parts = {safe_relative_path(rf.path) for rf in plan.files}
    can_prune_parts = True
    for pkg in plan.sophon:
        # Sophon owns its receipt (#1464); an unsure answer keeps every part.
        owned = sophon.owned_files(pkg, root)
        if not owned.certain:
            can_prune_parts = False
            break
        keep_parts.update(owned.paths)
    if can_prune_parts:
        _remove_stale_parts(root, keep_parts, {safe_relative_path(rf.path) for rf in plan.files})
        if plan.post_sync is not None:
            try:
                plan.post_sync(
                    plan, root, frozenset(keep_parts), lambda msg: say(Event("log", msg))
                )
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - post-sync cleanup never fails an install
                log.warning("post-sync cleanup failed for %s: %s", plan.game_tag, exc)
                say(Event("log", f"{plan.game_tag}: post-sync cleanup skipped ({exc})"))
    try:
        (root / DL_DIR).rmdir()  # only succeeds when nothing is left in it
    except OSError:
        pass

    _prune_dropped_members(plan, root, owned_before, superseded)
    kept = {PurePosixPath(archive.keep_as).name for archive in plan.archives if archive.keep_as}
    if kept:
        _prune_kept(root, kept)  # an older version's kept archive is no longer patchable from
    if plan.prune_files:
        _write_file_ledger(plan, root)
    _clear_pending_prune(plan, root)
    skipped = (
        len(plan.files) + len(plan.archives) + len(plan.sophon) - downloaded
    )
    return SyncSummary(downloaded=downloaded, skipped=skipped, fetched_bytes=fetched_bytes)
