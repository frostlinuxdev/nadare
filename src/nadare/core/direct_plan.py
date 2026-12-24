# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Download plans, sizes and slice grouping (#2322)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import sophon

if TYPE_CHECKING:
    from .archivepins import ArchivePin


#: Largest gap between adjacent wanted slices coalesced into one Range GET (#2120).
#: Covers per-entry container headers (~150-250 B in Perfect World <Pak>) without pulling big gaps.
_SLICE_COALESCE_GAP = 4 << 10
#: Largest coalesced multi-member Range span for streamed slices (#2120).
_SLICE_MAX_SPAN = 8 << 20
#: Range-fetch a slices pack only when the span bytes to fetch are strictly below this share of
#: the whole pack (#1969). Above it, one whole GET avoids extra round-trips and verifies the
#: container's own checksum directly.
_SLICE_RANGE_MAX_PERCENT = 95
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
    #: With ``unwrap == ("hdiff-delta",)``: what the patch writes, when its file list could be
    #: read before the download (#2888). ``None``: only ``installed_size`` is known.
    delta: DirDelta | None = None
    #: Where to keep this archive's file after it unpacked, so a later version can be patched
    #: from it: relative to the install dir, inside :data:`STATE_DIR` (#2116). ``""``: the
    #: archive is deleted after unpacking, as every other one is.
    keep_as: str = ""


#: ``Plan.extra`` flag: an update from any installed version downloads the whole plan again
#: (no delta Nadare can apply yet, e.g. Endfield #1936), so the plan's download total is
#: what the update downloads (#1966).
FULL_UPDATE_KEY = "update_is_full_download"


@dataclass(frozen=True)
class DirDelta:
    """What a directory diff writes beside the old install (#2888).

    Files that are the same in both versions and keep their path stay where they are, so they
    need no room. ``moved`` names the installed files copied to another path; their sizes are
    not in the patch.
    """

    new_size: int
    moved: tuple[str, ...] = ()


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


def delta_space(archive: Archive, root: Path) -> int:
    """Free bytes a directory diff needs under ``root``, the patch file itself not counted."""
    if archive.delta is None:
        return int(archive.installed_size or 0)
    need = archive.delta.new_size
    for rel in archive.delta.moved:
        try:
            need += (root / rel).stat().st_size
        except OSError:
            continue  # applying the patch reports the missing file
    return need


def _archive_size(archive: Archive) -> int:
    """The bytes an archive's download moves, from the plan (0 when the plan does not say)."""
    if archive.parts:
        return sum(int(_transfer_size(part) or 0) for part in archive.parts)
    return int(_transfer_size(archive.source) or 0)


def _transfer_size(rf: RemoteFile) -> int | None:
    """The bytes a download of ``rf`` moves: the compressed size for a packed file."""
    return rf.packed.size if rf.packed is not None else rf.size


@dataclass(frozen=True)
class _SliceSpan:
    """One contiguous Range GET covering one or more non-overlapping wanted slices."""

    start: int
    end: int  # exclusive
    members: tuple[tuple[Member, str], ...]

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


def _is_streamed_archive(archive: Archive) -> bool:
    whole_sha256 = bool(archive.source.sha256) or any(p.sha256 for p in archive.parts)
    if not archive.stream or whole_sha256:
        return False
    if archive.unwrap in (("7z",), ("zip",)):
        return True
    return _can_stream_slices(archive)
