# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Native Windows DLL provisioning and ``WINEDLLOVERRIDES`` helpers for external tools (#2131).

Some Windows patch tools (such as CPDD 0.6.22+, which renders through wgpu on DX12) crash under
Wine/Proton's builtin ``d3dcompiler_47.dll`` unless a native 64-bit copy sits in the same folder
as the tool executable and ``WINEDLLOVERRIDES`` enables native-then-builtin loading for that
process. Nadare never bundles Microsoft DLLs: it prefers the game's own copy, falls back to a
shared copy in the tool's cache directory, and as a last resort fetches only the redistributable
entry from Microsoft's Windows SDK NuGet package via HTTP Range requests.
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import logging
import os
import shutil
import struct
import tempfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import atomicfile, download
from .download import sha256_file as _sha256_file

log = logging.getLogger(__name__)

_PE_MACHINE_AMD64 = 0x8664
_PE_OPT_MAGIC_PE32PLUS = 0x020B
_MAX_LFANEW = 1 << 20
_MAX_EOCD_TAIL = 65535 + 22 + 20  # max ZIP comment + EOCD + ZIP64 locator
_MAX_CD_BYTES = 16 << 20
_MAX_REMOTE_ZIP = 1 << 30
_MAX_ENTRY_UNCOMPRESSED = 64 << 20
_MAX_SEARCH_DEPTH = 8
_MAX_SEARCH_DIRS = 500
_MAX_SEARCH_ENTRIES = 10_000


@dataclass(frozen=True)
class NativeDllSpec:
    """How to locate, verify and optionally Range-download one native 64-bit Windows DLL (#2131)."""

    #: DLL stem without ``.dll`` (also the cache subfolder and Wine override name).
    name: str
    #: Target filename next to the tool executable.
    filename: str
    #: Preferred paths relative to the game's install folder, checked before a bounded walk.
    preferred_relpaths: tuple[str, ...] = ()
    #: Backup NuGet/zip URL used only when the game folder and shared cache have no valid copy.
    backup_url: str = ""
    #: Member path inside the backup zip archive.
    backup_entry: str = ""
    #: Exact expected uncompressed byte size of ``backup_entry``.
    backup_size: int = 0
    #: Exact expected lowercase SHA-256 hex digest of ``backup_entry``.
    backup_sha256: str = ""


#: Microsoft Windows SDK 10.0.26100.3323 redistributable x64 d3dcompiler_47.dll (#2131).
D3DCOMPILER_47 = NativeDllSpec(
    name="d3dcompiler_47",
    filename="d3dcompiler_47.dll",
    preferred_relpaths=(
        "AzurPromiliaJP_Data/Plugins/x86_64/VuplexWebViewChromium/d3dcompiler_47.dll",
    ),
    backup_url=(
        "https://api.nuget.org/v3-flatcontainer/microsoft.windows.sdk.cpp/"
        "10.0.26100.3323/microsoft.windows.sdk.cpp.10.0.26100.3323.nupkg"
    ),
    backup_entry="c/Redist/D3D/x64/d3dcompiler_47.dll",
    backup_size=4691520,
    backup_sha256="7120a30bf96b52842a21a9ba0309ad6e591d47e1829af88aa01cf21b956a3e3a",
)

SPECS: dict[str, NativeDllSpec] = {
    D3DCOMPILER_47.name: D3DCOMPILER_47,
}


# --------------------------------------------------------------------------- PE32+ x86-64 check


def is_pe64_x86_64(data: bytes) -> bool:
    """True when ``data`` starts with a valid PE32+ x86-64 header (``MZ`` + machine ``0x8664``)."""
    if len(data) < 0x40 or data[:2] != b"MZ":
        return False
    (e_lfanew,) = struct.unpack_from("<I", data, 0x3C)
    if e_lfanew < 0x40 or e_lfanew > _MAX_LFANEW or e_lfanew + 24 > len(data):
        return False
    if data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        return False
    (machine,) = struct.unpack_from("<H", data, e_lfanew + 4)
    if machine != _PE_MACHINE_AMD64:
        return False
    (opt_size,) = struct.unpack_from("<H", data, e_lfanew + 20)
    if opt_size >= 2:
        if e_lfanew + 26 > len(data):
            return False
        (opt_magic,) = struct.unpack_from("<H", data, e_lfanew + 24)
        if opt_magic != _PE_OPT_MAGIC_PE32PLUS:
            return False
    return True


def is_pe64_x86_64_file(path: Path) -> bool:
    """True when ``path`` is a regular non-symlink file carrying a PE32+ x86-64 header."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as handle:
            dos = handle.read(0x40)
            if len(dos) < 0x40 or dos[:2] != b"MZ":
                return False
            (e_lfanew,) = struct.unpack_from("<I", dos, 0x3C)
            if e_lfanew < 0x40 or e_lfanew > _MAX_LFANEW:
                return False
            handle.seek(e_lfanew)
            nt = handle.read(26)
    except OSError:
        return False
    if len(nt) < 24 or nt[:4] != b"PE\x00\x00":
        return False
    (machine,) = struct.unpack_from("<H", nt, 4)
    if machine != _PE_MACHINE_AMD64:
        return False
    (opt_size,) = struct.unpack_from("<H", nt, 20)
    if opt_size >= 2:
        if len(nt) < 26:
            return False
        (opt_magic,) = struct.unpack_from("<H", nt, 24)
        if opt_magic != _PE_OPT_MAGIC_PE32PLUS:
            return False
    return True


# --------------------------------------------------------------------------- file helpers


def _same_file(src: Path, dst: Path) -> bool:
    """True when ``dst`` is a regular non-symlink file matching ``src`` in size and SHA-256."""
    try:
        if dst.is_symlink() or not dst.is_file():
            return False
        if src.stat().st_size != dst.stat().st_size:
            return False
        return _sha256_file(src) == _sha256_file(dst)
    except OSError:
        return False


def _copy_if_different(src: Path, dst: Path) -> bool:
    """Atomically copy ``src`` to ``dst`` when missing or differing in size+sha256."""
    if _same_file(src, dst):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out, 1 << 20)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return True


def _no_symlink_components(root: Path, rel: str) -> Path | None:
    """Resolve ``root / rel`` step by step, returning ``None`` if any component is a symlink."""
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    return cur


# --------------------------------------------------------------------------- source (a): install


def find_in_install(
    install_root: Path,
    spec: NativeDllSpec,
    *,
    max_depth: int = _MAX_SEARCH_DEPTH,
    max_dirs: int = _MAX_SEARCH_DIRS,
    max_entries: int = _MAX_SEARCH_ENTRIES,
) -> Path | None:
    """Locate a valid 64-bit ``spec.filename`` in ``install_root``, preferred paths first (#2131).

    Skips symlinks (files and directories) and bounds the breadth-first walk so large game trees
    stay fast.
    """
    root = Path(install_root)
    if not root.is_dir():
        return None
    for rel in spec.preferred_relpaths:
        preferred = _no_symlink_components(root, rel)
        if preferred is not None and is_pe64_x86_64_file(preferred):
            return preferred

    wanted = spec.filename.casefold()
    queue: collections.deque[tuple[Path, int]] = collections.deque([(root, 0)])
    dirs_seen = 0
    entries_seen = 0
    while queue and dirs_seen < max_dirs and entries_seen < max_entries:
        folder, depth = queue.popleft()
        dirs_seen += 1
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())
        except OSError:
            continue
        for entry in entries:
            entries_seen += 1
            if entries_seen > max_entries:
                return None
            try:
                if entry.is_file(follow_symlinks=False):
                    if entry.name.casefold() == wanted:
                        candidate = Path(entry.path)
                        if is_pe64_x86_64_file(candidate):
                            return candidate
                elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                    if not entry.name.startswith(".nadare"):
                        queue.append((Path(entry.path), depth + 1))
            except OSError:
                continue
    return None


# --------------------------------------------------------------------------- source (b): cache


def shared_cache_path(cache_dir: Path, spec: NativeDllSpec) -> Path:
    """Shared per-tool cached copy, kept across :func:`externalpatch.prune_cache` runs (#2131)."""
    return Path(cache_dir) / spec.name / spec.filename


# --------------------------------------------------------------------------- source (c): Range zip


def _find_eocd(tail: bytes) -> int:
    search_from = len(tail) - 22
    while search_from >= 0:
        pos = tail.rfind(b"PK\x05\x06", 0, search_from + 4)
        if pos < 0:
            break
        (comment_len,) = struct.unpack_from("<H", tail, pos + 20)
        if pos + 22 + comment_len == len(tail):
            return pos
        search_from = pos - 1
    raise ValueError("ZIP end-of-central-directory not found")


def _parse_zip64_extra(
    extra: bytes, uncomp_size: int, comp_size: int, local_offset: int
) -> tuple[int, int, int]:
    pos = 0
    while pos + 4 <= len(extra):
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + data_size > len(extra):
            break
        if header_id == 0x0001:
            sub = pos
            end = pos + data_size
            if uncomp_size == 0xFFFFFFFF and sub + 8 <= end:
                (uncomp_size,) = struct.unpack_from("<Q", extra, sub)
                sub += 8
            if comp_size == 0xFFFFFFFF and sub + 8 <= end:
                (comp_size,) = struct.unpack_from("<Q", extra, sub)
                sub += 8
            if local_offset == 0xFFFFFFFF and sub + 8 <= end:
                (local_offset,) = struct.unpack_from("<Q", extra, sub)
            return uncomp_size, comp_size, local_offset
        pos += data_size
    return uncomp_size, comp_size, local_offset


def _find_cd_entry(cd: bytes, wanted: str) -> tuple[int, int, int, int, int]:
    """Find ``wanted`` in central directory bytes; return ``(method, comp, uncomp, off, crc)``."""
    pos = 0
    while pos + 46 <= len(cd):
        (
            sig,
            _ver_made,
            _ver_need,
            flags,
            method,
            _mtime,
            _mdate,
            crc32,
            comp_size,
            uncomp_size,
            name_len,
            extra_len,
            comment_len,
            _disk_start,
            _int_attr,
            _ext_attr,
            local_offset,
        ) = struct.unpack_from("<4sHHHHHHIIIHHHHHII", cd, pos)
        if sig != b"PK\x01\x02":
            break
        end = pos + 46 + name_len + extra_len + comment_len
        if end > len(cd):
            break
        name_bytes = cd[pos + 46 : pos + 46 + name_len]
        encoding = "utf-8" if (flags & 0x800) else "cp437"
        name = name_bytes.decode(encoding, "replace")
        if name == wanted:
            if 0xFFFFFFFF in (uncomp_size, comp_size, local_offset):
                extra = cd[pos + 46 + name_len : pos + 46 + name_len + extra_len]
                uncomp_size, comp_size, local_offset = _parse_zip64_extra(
                    extra, uncomp_size, comp_size, local_offset
                )
            return method, comp_size, uncomp_size, local_offset, crc32
        pos = end
    raise ValueError(f"ZIP entry not found: {wanted}")


def fetch_from_zip_range(
    url: str,
    entry: str,
    *,
    expected_size: int,
    expected_sha256: str,
    fetch_range: Callable[..., tuple[bytes, int]] = download.http_range,
    cancel: Any = None,
) -> bytes:
    """Fetch a single ZIP member via HTTP Range requests and verify size, SHA-256 and PE64 (#2131).

    Reads only the EOCD tail, the central directory, the entry's local header and its compressed
    bytes, then inflates raw deflate (``wbits=-15``). Never downloads the whole archive.
    """
    _, total = fetch_range(url, 0, 0, cancel=cancel)
    if total < 22 or total > _MAX_REMOTE_ZIP:
        raise ValueError(f"unusable remote archive size: {total}")

    tail_len = min(total, _MAX_EOCD_TAIL)
    tail_start = total - tail_len
    tail, _ = fetch_range(url, tail_start, total - 1, cancel=cancel)
    eocd_pos = _find_eocd(tail)
    _d, _cd_d, _de, total_entries, cd_size, cd_offset = struct.unpack_from(
        "<HHHHII", tail, eocd_pos + 4
    )
    if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF or total_entries == 0xFFFF:
        if eocd_pos < 20 or tail[eocd_pos - 20 : eocd_pos - 16] != b"PK\x06\x07":
            raise ValueError("ZIP64 EOCD locator missing")
        (z64_off,) = struct.unpack_from("<Q", tail, eocd_pos - 12)
        if z64_off + 56 > total:
            raise ValueError("ZIP64 EOCD offset out of bounds")
        z64, _ = fetch_range(url, z64_off, z64_off + 55, cancel=cancel)
        if z64[:4] != b"PK\x06\x06":
            raise ValueError("invalid ZIP64 EOCD signature")
        cd_size, cd_offset = struct.unpack_from("<QQ", z64, 40)

    if cd_size <= 0 or cd_size > _MAX_CD_BYTES or cd_offset + cd_size > total:
        raise ValueError("ZIP central directory bounds are unusable")

    cd_bytes, _ = fetch_range(url, cd_offset, cd_offset + cd_size - 1, cancel=cancel)
    method, comp_size, uncomp_size, local_offset, crc32 = _find_cd_entry(cd_bytes, entry)

    if method not in (0, 8):
        raise ValueError(f"unsupported ZIP compression method: {method}")
    if expected_size > 0 and uncomp_size != expected_size:
        raise ValueError(f"unexpected uncompressed size: {uncomp_size} != {expected_size}")
    max_comp = max(expected_size * 2, 16 << 20)
    if comp_size <= 0 or comp_size > max_comp or local_offset + 30 > total:
        raise ValueError("ZIP entry bounds are unusable")

    lh, _ = fetch_range(url, local_offset, local_offset + 29, cancel=cancel)
    if lh[:4] != b"PK\x03\x04":
        raise ValueError("invalid ZIP local file header signature")
    lh_name_len, lh_extra_len = struct.unpack_from("<HH", lh, 26)
    data_start = local_offset + 30 + lh_name_len + lh_extra_len
    data_end = data_start + comp_size - 1
    if data_end >= total:
        raise ValueError("ZIP entry data exceeds archive length")

    comp_data, _ = fetch_range(url, data_start, data_end, cancel=cancel)
    if method == 8:
        limit = expected_size + 1 if expected_size > 0 else _MAX_ENTRY_UNCOMPRESSED + 1
        decomp = zlib.decompressobj(-15)
        payload = decomp.decompress(comp_data, limit)
        if len(payload) >= limit or decomp.unconsumed_tail:
            raise ValueError("inflated ZIP entry exceeds size limit")
        payload += decomp.flush()
        if not decomp.eof:
            raise ValueError("truncated deflate stream")
    else:
        payload = comp_data

    if (zlib.crc32(payload) & 0xFFFFFFFF) != crc32:
        raise ValueError("ZIP entry CRC-32 mismatch")
    if len(payload) != expected_size:
        raise ValueError(f"inflated size mismatch: {len(payload)} != {expected_size}")
    actual_sha = hashlib.sha256(payload).hexdigest()
    if actual_sha != expected_sha256.lower():
        raise ValueError("SHA-256 mismatch for downloaded DLL")
    if not is_pe64_x86_64(payload):
        raise ValueError("downloaded DLL is not a 64-bit PE32+ image")
    return payload


# --------------------------------------------------------------------------- orchestration


def ensure_dll(
    spec: NativeDllSpec,
    target_dir: Path,
    install_root: Path,
    cache_dir: Path,
    *,
    fetch_range: Callable[..., tuple[bytes, int]] = download.http_range,
    cancel: Any = None,
) -> Path | None:
    """Ensure ``target_dir / spec.filename`` holds a 64-bit copy; return its path or ``None``.

    Source order (#2131):
    1. Game install copy (preferred path, then bounded search; PE32+ x86-64 only).
    2. Shared cached copy in ``<cache_dir>/<spec.name>/<spec.filename>``.
    3. Backup Range download from Microsoft's Windows SDK NuGet package (verified by size+sha256).
    4. None found: log and return ``None`` so the caller can still run the tool.
    """
    target = Path(target_dir) / spec.filename
    shared = shared_cache_path(cache_dir, spec)

    # (a) Game's own copy
    game_copy = find_in_install(install_root, spec)
    if game_copy is not None:
        try:
            _copy_if_different(game_copy, target)
            with contextlib.suppress(OSError):
                _copy_if_different(game_copy, shared)
        except OSError as exc:
            log.warning("could not copy %s from game folder %s: %s", spec.filename, game_copy, exc)
            return None
        log.info("native DLL %s ready from game folder (%s)", spec.filename, game_copy)
        return target

    # (b) Shared copy from an earlier run
    if is_pe64_x86_64_file(shared):
        try:
            _copy_if_different(shared, target)
        except OSError as exc:
            log.warning("could not copy %s from cache %s: %s", spec.filename, shared, exc)
            return None
        log.info("native DLL %s ready from tool cache (%s)", spec.filename, shared)
        return target

    # (c) Backup Range download from Windows SDK NuGet package
    if spec.backup_url and spec.backup_entry and spec.backup_size > 0 and spec.backup_sha256:
        try:
            payload = fetch_from_zip_range(
                spec.backup_url,
                spec.backup_entry,
                expected_size=spec.backup_size,
                expected_sha256=spec.backup_sha256,
                fetch_range=fetch_range,
                cancel=cancel,
            )
            atomicfile.write(shared, payload, mode=0o644, make_parent=True)
            _copy_if_different(shared, target)
        except (download.DownloadError, OSError, ValueError, struct.error, zlib.error) as exc:
            log.info("native DLL %s backup download unavailable: %s", spec.filename, exc)
            return None
        log.info("native DLL %s ready from backup download (Windows SDK NuGet)", spec.filename)
        return target

    log.info("native DLL %s not found in game folder or cache; running without it", spec.filename)
    return None


def ensure_for_tool(
    tool: Any,
    exe: Path,
    install_root: Path,
    cache_dir: Path,
    *,
    cancel: Any = None,
) -> tuple[Path, ...]:
    """Ensure every DLL listed in ``tool.native_dlls`` sits beside ``exe``; return placed paths."""
    names: tuple[str, ...] = tuple(getattr(tool, "native_dlls", ()))
    if not names:
        return ()
    target_dir = Path(exe).parent
    placed: list[Path] = []
    for name in names:
        spec = SPECS.get(name)
        if spec is None:
            continue
        path = ensure_dll(spec, target_dir, install_root, cache_dir, cancel=cancel)
        if path is not None:
            placed.append(path)
    return tuple(placed)


def overrides_for_tool(tool: Any) -> tuple[str, ...]:
    """``WINEDLLOVERRIDES`` entries (``<name>=n,b``) needed by ``tool``, if any (#2131)."""
    return tuple(f"{name}=n,b" for name in getattr(tool, "native_dlls", ()))


def _dll_key(name: str) -> str:
    """One DLL name as Wine compares it: lower case, no ``.dll``."""
    return name.strip().lower().removesuffix(".dll")


def _override_dll_names(entry: str) -> set[str]:
    lhs = entry.split("=", 1)[0]
    return {_dll_key(part) for part in lhs.split(",") if part.strip()}


def merge_winedlloverrides(existing: str, overrides: Sequence[str]) -> str:
    """Merge ``overrides`` into ``existing`` ``WINEDLLOVERRIDES`` without duplicates (#2131)."""
    parts = [p.strip() for p in existing.split(";") if p.strip()]
    seen: set[str] = set()
    for part in parts:
        seen.update(_override_dll_names(part))
    for item in overrides:
        cleaned = item.strip()
        if not cleaned:
            continue
        names = _override_dll_names(cleaned)
        if names and names.issubset(seen):
            continue
        parts.append(cleaned)
        seen.update(names)
    return ";".join(parts)


def _override_entry_parts(entry: str) -> tuple[list[str], str | None]:
    """The DLL names of one ``WINEDLLOVERRIDES`` entry as written, and its mode or ``None``."""
    lhs, sep, rhs = entry.partition("=")
    names = [part.strip() for part in lhs.split(",") if part.strip()]
    return names, (rhs.strip() if sep else None)


def merge_player_winedlloverrides(existing: str, wanted: str) -> str:
    """Merge a player's ``WINEDLLOVERRIDES`` into Nadare's, the player's DLLs winning.

    A DLL named on both sides keeps the player's mode; Nadare's other DLLs stay, and an
    entry naming several DLLs is split so only the DLLs the player named leave it. The
    player's entries follow Nadare's, as a later entry wins in Wine. An empty ``wanted``
    returns ``existing`` unchanged.
    """
    incoming = [p.strip() for p in wanted.split(";") if p.strip()]
    if not incoming:
        return existing
    claimed: set[str] = set()
    for entry in incoming:
        claimed.update(_override_dll_names(entry))
    parts: list[str] = []
    for entry in (p.strip() for p in existing.split(";") if p.strip()):
        names, mode = _override_entry_parts(entry)
        kept = [name for name in names if _dll_key(name) not in claimed]
        if not kept:
            continue
        parts.append(f"{','.join(kept)}={mode}" if mode is not None else ",".join(kept))
    parts.extend(incoming)
    return ";".join(parts)


def missing_for_exe(tool: Any, exe: Path) -> tuple[str, ...]:
    """The ``tool.native_dlls`` stems missing (or invalid) next to ``exe`` (#2131)."""
    names: tuple[str, ...] = tuple(getattr(tool, "native_dlls", ()))
    if not names:
        return ()
    folder = Path(exe).parent
    missing: list[str] = []
    for name in names:
        spec = SPECS.get(name)
        filename = spec.filename if spec is not None else f"{name}.dll"
        if not is_pe64_x86_64_file(folder / filename):
            missing.append(name)
    return tuple(missing)


def missing_dll_hint(tool: Any, dll_names: Sequence[str] | None = None) -> str:
    """One plain sentence for an all-crashed error when a native DLL could not be placed (#2131)."""
    names = tuple(dll_names) if dll_names is not None else tuple(getattr(tool, "native_dlls", ()))
    if not names:
        return ""
    short = str(getattr(tool, "short", "") or "The tool")
    files = ", ".join(f"{name}.dll" for name in names)
    return (
        f"{short} needs {files} under Proton, and none was found in the game folder "
        "or could be downloaded."
    )
