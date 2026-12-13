# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Endfield's own update archive: patch one installed version to the next (#1936).

The publisher offers, for some installed versions, an archive of the files that changed: whole
new files and binary diffs (``HDIFFSF20``, applied by :mod:`nadare.core.hpatch`), split into
parts and encrypted (WinZip AES), with a list (``patch.json``) of what each target file must
be once rebuilt. This module downloads the parts, rebuilds what it can, checks the md5 of every
rebuilt file before it replaces anything, and reports what it could not do.

It is a speed-up only. The backend runs the full sync of the whole package afterwards, which
checks every installed file and fetches whatever this left behind; anything that stops the
patch as a whole (:class:`PatchUnavailable`) leaves the update to that full sync.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import shutil
import stat
import struct
import sys
import threading
import zipfile
import zlib
from array import array
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlsplit

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import directdl, hpatch
from .events import Cancelled

#: The plan's extra key holding the :class:`PatchInfo` for the installed version.
EXTRA_KEY = "endfield_patch"
#: The plan's extra key saying why there is no patch (logged once, by the backend).
NO_PATCH_KEY = "endfield_no_patch"
#: Under the install's state folder: the downloaded parts, kept across a stop to resume.
WORK_DIR = "endfield-patch"


#: Room kept free beyond the publisher's own peak figure.
SPARE_BYTES = 512 * 1024 * 1024
#: Where the archive keeps the diffs that ``patch.json`` names.
DIFF_PREFIX = "vfs_files/vfs_patch/"
DELETE_LIST = "delete_files.txt"
#: The only ``diffType`` applied here; the others are left to the full sync.
APPLIED_TYPE = 1

_CHUNK = 1 << 20
_AES_EXTRA = 0x9901
_AES_METHOD = 99
_MAC_SIZE = 10
_SALT = {1: 8, 2: 12, 3: 16}

Fetch = Callable[..., bytes]
Download = Callable[..., None]


class PatchUnavailable(directdl.DirectError):
    """The patch cannot be used at all: the full download does the whole update."""


class AesZipError(directdl.DirectError):
    """An archive entry could not be read: wrong password, damaged or not a supported kind."""


@dataclass(frozen=True)
class PatchInfo:
    """The publisher's patch from one installed version, as the version check reports it."""

    from_version: str
    to_version: str
    parts: tuple[directdl.RemoteFile, ...]
    package_size: int
    total_size: int
    info: directdl.RemoteFile
    password: str = field(repr=False)


def _int(value: Any, what: str) -> int:
    if isinstance(value, bool):
        raise directdl.DirectError(f"{what} is not a size")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise directdl.DirectError(f"{what} is not a size") from None
    if number <= 0:
        raise directdl.DirectError(f"{what} is not positive")
    return number


def _md5_text(value: Any, what: str) -> str:
    if not isinstance(value, str) or len(value) != 32:
        raise directdl.DirectError(f"{what} has no md5")
    try:
        int(value, 16)
    except ValueError:
        raise directdl.DirectError(f"{what} has no md5") from None
    return value.lower()


def _file_name(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not name:
        raise directdl.DirectError("patch url has no file name")
    return directdl.safe_relative_path(quote(unquote(name), safe=""))


def _plain_file_name(name: object) -> bool:
    """Whether a part's name is one file name in the work folder, as :func:`_file_name` makes."""
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and not any(char in name for char in "/\\\0")
    )


def from_reply(patch: Any, from_version: str, to_version: str) -> PatchInfo:
    """Read the version check's ``patch`` object; :class:`~directdl.DirectError` if unusable."""
    if not isinstance(patch, Mapping):
        raise directdl.DirectError("no patch object")
    for what, version in (("installed", from_version), ("new", to_version)):
        if not directdl.plain_version_name(version):
            raise directdl.DirectError(f"the {what} version is not a plain version name")
    raw_parts = patch.get("patches")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise directdl.DirectError("the patch has no parts")
    parts: list[directdl.RemoteFile] = []
    for index, raw in enumerate(raw_parts, start=1):
        if not isinstance(raw, Mapping):
            raise directdl.DirectError(f"patch part {index} is not an object")
        url = directdl.require_https(raw.get("url"), f"patch part {index} url")
        parts.append(
            directdl.RemoteFile(
                path=_file_name(url),
                url=url,
                size=_int(raw.get("package_size"), f"patch part {index} size"),
                md5=_md5_text(raw.get("md5"), f"patch part {index}"),
            )
        )
    if len({part.path for part in parts}) != len(parts):
        raise directdl.DirectError("patch parts share a name")
    package_size = _int(patch.get("package_size"), "patch package_size")
    if package_size != sum(int(part.size or 0) for part in parts):
        raise directdl.DirectError("patch package_size is not the sum of its parts")
    total_size = _int(patch.get("total_size"), "patch total_size")
    info_url = directdl.require_https(patch.get("v2_patch_info_url"), "patch list url")
    info = directdl.RemoteFile(
        path="patch.json",
        url=info_url,
        size=_int(patch.get("v2_patch_info_size"), "patch list size"),
        md5=_md5_text(patch.get("v2_patch_info_md5"), "patch list"),
    )
    password = patch.get("cd_key")
    if not isinstance(password, str) or not password:
        raise directdl.DirectError("the patch has no archive key")
    return PatchInfo(
        from_version=from_version,
        to_version=to_version,
        parts=tuple(parts),
        package_size=package_size,
        total_size=max(total_size, package_size),
        info=info,
        password=password,
    )


# ---- reading the archive ---------------------------------------------------------------------


def _aes_field(extra: bytes) -> tuple[int, int, int] | None:
    """``(vendor version, strength, real method)`` of a WinZip AES extra field, if present."""
    offset = 0
    while offset + 4 <= len(extra):
        tag, size = struct.unpack_from("<HH", extra, offset)
        body = extra[offset + 4 : offset + 4 + size]
        if tag == _AES_EXTRA and len(body) >= 7 and body[2:4] == b"AE":
            (version,) = struct.unpack_from("<H", body, 0)
            (method,) = struct.unpack_from("<H", body, 5)
            return version, body[4], method
        offset += 4 + size
    return None


class _CtrStream:
    """WinZip's AES-CTR: a little-endian block counter starting at 1."""

    def __init__(self, key: bytes) -> None:
        self._ecb = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        self._counter = 1
        self._left = b""

    def _keystream(self, size: int) -> bytes:
        blocks = (size + 15) // 16
        counters = array("Q", bytes(16 * blocks))
        counters[0::2] = array("Q", range(self._counter, self._counter + blocks))
        if sys.byteorder == "big":
            counters.byteswap()
        self._counter += blocks
        return self._ecb.update(counters.tobytes())

    def apply(self, data: bytes) -> bytes:
        stream = self._left
        if len(stream) < len(data):
            stream += self._keystream(len(data) - len(stream))
        self._left = stream[len(data) :]
        size = len(data)
        mixed = int.from_bytes(data, "little") ^ int.from_bytes(stream[:size], "little")
        return mixed.to_bytes(size, "little")


class AesZip:
    """A (possibly split, possibly AES-encrypted) zip read entry by entry.

    The central directory is read by :mod:`zipfile`; each entry's data is decrypted,
    authenticated (HMAC-SHA1) and inflated here, in chunks, so a large entry never sits in
    memory. Every entry is checked against its declared size, and the authentication code is
    checked before :meth:`extract` reports success.
    """

    def __init__(self, paths: Sequence[Path], password: str) -> None:
        self._password = password.encode("utf-8")
        self._raw = directdl._JoinedFile([Path(p) for p in paths])
        self._fh: BinaryIO = io.BufferedReader(self._raw, buffer_size=_CHUNK)
        try:
            self._zip = zipfile.ZipFile(self._fh)
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            self._fh.close()
            raise AesZipError(f"the patch archive cannot be read ({exc})") from None
        self._infos = {info.filename: info for info in self._zip.infolist()}

    def __enter__(self) -> AesZip:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._zip.close()
        self._fh.close()

    def names(self) -> list[str]:
        return list(self._infos)

    def __contains__(self, name: str) -> bool:
        return name in self._infos

    def _data_offset(self, info: zipfile.ZipInfo) -> int:
        self._fh.seek(info.header_offset)
        header = self._fh.read(30)
        if len(header) != 30 or header[:4] != b"PK\x03\x04":
            raise AesZipError(f"{info.filename}: bad local header")
        name_size, extra_size = struct.unpack_from("<HH", header, 26)
        return info.header_offset + 30 + name_size + extra_size

    def _read_exact(self, size: int) -> bytes:
        data = self._fh.read(size)
        if len(data) != size:
            raise AesZipError("the patch archive ends early")
        return data

    def check_password(self) -> None:
        """Raise :class:`AesZipError` if the password does not open the first encrypted entry."""
        for info in self._infos.values():
            aes = _aes_field(info.extra)
            if info.compress_type == _AES_METHOD and aes is not None:
                self._keys(info, aes[1])
                return

    def _keys(self, info: zipfile.ZipInfo, strength: int) -> tuple[bytes, bytes]:
        salt_size = _SALT.get(strength)
        if salt_size is None:
            raise AesZipError(f"{info.filename}: unknown AES strength {strength}")
        self._fh.seek(self._data_offset(info))
        salt = self._read_exact(salt_size)
        check = self._read_exact(2)
        key_size = salt_size * 2
        keys = hashlib.pbkdf2_hmac("sha1", self._password, salt, 1000, 2 * key_size + 2)
        if not hmac.compare_digest(keys[2 * key_size :], check):
            raise AesZipError("wrong password for the patch archive")
        return keys[:key_size], keys[key_size : 2 * key_size]

    def _chunks(self, name: str, cancel: Any = None) -> Iterator[bytes]:
        info = self._infos.get(name)
        if info is None:
            raise AesZipError(f"{name}: not in the patch archive")
        aes = _aes_field(info.extra)
        crypt: _CtrStream | None = None
        mac = None
        if info.compress_type == _AES_METHOD:
            if aes is None:
                raise AesZipError(f"{name}: encrypted without an AES field")
            vendor, strength, method = aes
            enc_key, mac_key = self._keys(info, strength)
            crypt = _CtrStream(enc_key)
            mac = hmac.new(mac_key, digestmod=hashlib.sha1)
            body = info.compress_size - _SALT[strength] - 2 - _MAC_SIZE
            check_crc = vendor == 1
        else:
            if info.flag_bits & 1:
                raise AesZipError(f"{name}: an encryption this reader does not know")
            method = info.compress_type
            self._fh.seek(self._data_offset(info))
            body = info.compress_size
            check_crc = True
        if body < 0 or method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise AesZipError(f"{name}: unsupported entry")
        inflate = zlib.decompressobj(-15) if method == zipfile.ZIP_DEFLATED else None
        left = body
        written = 0
        crc = 0
        while left > 0:
            if cancel is not None:
                cancel.raise_if_cancelled()
            data = self._read_exact(min(_CHUNK, left))
            left -= len(data)
            if crypt is not None and mac is not None:
                mac.update(data)
                data = crypt.apply(data)
            if inflate is not None:
                data = inflate.decompress(data)
            written += len(data)
            if written > info.file_size:
                raise AesZipError(f"{name}: longer than declared")
            if check_crc:
                crc = zlib.crc32(data, crc)
            yield data
        if inflate is not None:
            tail = inflate.flush()
            written += len(tail)
            if check_crc:
                crc = zlib.crc32(tail, crc)
            if tail:
                yield tail
            if not inflate.eof:
                raise AesZipError(f"{name}: compressed data ends early")
        if mac is not None:
            code = self._read_exact(_MAC_SIZE)
            if not hmac.compare_digest(mac.digest()[:_MAC_SIZE], code):
                raise AesZipError(f"{name}: failed its authentication check")
        if written != info.file_size:
            raise AesZipError(f"{name}: {written} bytes, expected {info.file_size}")
        if check_crc and crc != info.CRC:
            raise AesZipError(f"{name}: CRC mismatch")

    def read(self, name: str) -> bytes:
        return b"".join(self._chunks(name))

    def extract(self, name: str, out: Path, *, cancel: Any = None) -> int:
        """Write entry ``name`` to ``out`` (removed again on any failure); return its size."""
        size = 0
        try:
            # O_NOFOLLOW: the work folder is writable by the game, so a link planted at
            # ``out`` must not send the write elsewhere (#2266).
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            flags |= getattr(os, "O_CLOEXEC", 0)
            with os.fdopen(os.open(out, flags, 0o644), "wb") as handle:
                for data in self._chunks(name, cancel):
                    handle.write(data)
                    size += len(data)
        except BaseException:
            out.unlink(missing_ok=True)
            raise
        return size


# ---- applying --------------------------------------------------------------------------------


@dataclass
class Outcome:
    patched: int = 0
    whole: int = 0
    already: int = 0
    left: list[str] = field(default_factory=list)
    downloaded_bytes: int = 0
    deletes: tuple[str, ...] = ()


def describe(outcome: Outcome) -> str:
    text = f"{outcome.patched} patched, {outcome.whole} whole"
    if outcome.already:
        text += f", {outcome.already} already current"
    if outcome.left:
        text += f", {len(outcome.left)} left to the full download"
    return text


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _md5_of(path: Path, cancel: Any = None) -> str:
    digest = hashlib.md5()  # noqa: S324 - the publisher's own file checksum
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            if cancel is not None:
                cancel.raise_if_cancelled()
            digest.update(chunk)
    return digest.hexdigest()


def _regular_size(path: Path) -> int | None:
    """The size of ``path`` if it is a regular file (not followed if a link), else ``None``."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _load_list(info: PatchInfo, fetch: Fetch) -> list[Mapping[str, Any]]:
    try:
        data = fetch(info.info.url, None)
    except directdl.DirectError as exc:
        raise PatchUnavailable(f"the patch list could not be fetched ({exc})") from None
    if info.info.size is not None and len(data) != info.info.size:
        raise PatchUnavailable("the patch list has the wrong size")
    if hashlib.md5(data).hexdigest() != info.info.md5:  # noqa: S324
        raise PatchUnavailable("the patch list does not match its md5")
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, ValueError):
        raise PatchUnavailable("the patch list is not JSON") from None
    if not isinstance(payload, Mapping) or not isinstance(payload.get("files"), list):
        raise PatchUnavailable("the patch list has no files")
    if str(payload.get("version") or "") != info.to_version:
        raise PatchUnavailable(f"the patch list is for {payload.get('version')!r}")
    return [entry for entry in payload["files"] if isinstance(entry, Mapping)]


def _check_work_path(root: Path, work: Path) -> None:
    """Refuse a symlink or non-folder anywhere on ``.nadare/endfield-patch/<from>-<to>`` (#2266)."""
    for candidate in (root / directdl.STATE_DIR / WORK_DIR, work):
        try:
            mode = candidate.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PatchUnavailable(f"cannot inspect {candidate.name}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise PatchUnavailable(
                f"{candidate.name} in the patch work folder is a symlink; remove it and retry"
            )
        if not stat.S_ISDIR(mode):
            raise PatchUnavailable(f"{candidate.name} in the patch work folder is not a folder")


def _clear_work(root: Path, keep: Path | None = None) -> None:
    base = root / directdl.STATE_DIR / WORK_DIR
    if _regular_size(base) is not None or base.is_symlink():
        base.unlink()
        return
    if not base.is_dir():
        return
    if keep is None:
        shutil.rmtree(base, ignore_errors=True)
        return
    for child in base.iterdir():
        if child != keep:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)


def _write_bytes(root: Path, entries: list[Mapping[str, Any]]) -> int:
    """Bytes the apply step writes beside the old files before any of them is removed (#2371).

    Every new file is written before the delete list runs, so the disk holds the old game, the
    download and all the new files at once. A file already at its new size is counted as done
    (the apply checks its md5 and rewrites it only if it differs). Room for the largest diff while
    it is unpacked is added. Files the apply leaves to the full download are not counted.
    """
    total = 0
    largest_diff = 0
    for entry in entries:
        steps = entry.get("patch")
        if entry.get("diffType") != APPLIED_TYPE or not (steps or entry.get("local_path")):
            continue
        try:
            size = int(entry.get("size"))
            target = directdl._safe_destination_path(
                root, directdl.safe_relative_path(entry.get("name")), directory=False
            )
        except (TypeError, ValueError, directdl.DirectError):
            continue  # the apply refuses this file too
        if _regular_size(target) == size:
            continue
        total += max(0, size)
        if steps and isinstance(steps, list) and isinstance(steps[0], Mapping):
            try:
                largest_diff = max(largest_diff, int(steps[0].get("patch_size")))
            except (TypeError, ValueError):
                continue
    return total + largest_diff


def peak_bytes(info: PatchInfo, work: Path, writes: int) -> int:
    """Additional room beside the old game, including patch staging (#2371, #2375)."""
    held = 0
    for part in info.parts:
        for candidate in (work / part.path, work / (part.path + ".part")):
            size = _regular_size(candidate)
            if size is not None:
                held += min(size, int(part.size or 0))
    # The publisher's total may or may not cover what the files unpack to; the larger of it and
    # the download plus the new files counted from the list is the peak (#2371).
    return (
        max(info.total_size - held, info.package_size - held + writes, 0) + SPARE_BYTES
    )


def _download_parts(
    info: PatchInfo,
    work: Path,
    *,
    writes: int,
    download: Download,
    free_bytes: Callable[[Path], int],
    emit: Any,
    cancel: Any,
) -> tuple[list[Path], int]:
    need = peak_bytes(info, work, writes)
    try:
        free = free_bytes(work.parent)
    except Exception as exc:  # noqa: BLE001 - an unknown free space is no patch
        raise PatchUnavailable(f"free space unknown ({exc})") from None
    if free < need:
        raise PatchUnavailable(
            f"not enough free space for the patch ({free} bytes free, {need} needed:"
            f" the download and {writes} bytes of new files written before the old ones go)"
        )
    paths: list[Path] = []
    fetched = 0
    for part in info.parts:
        path = work / part.path
        before = _regular_size(path) if _regular_size(path) == part.size else None
        partial = _regular_size(path.with_name(path.name + ".part")) or 0
        download(part, path, emit=emit, cancel=cancel)
        if before is None:
            fetched += max(0, int(part.size or 0) - min(partial, int(part.size or 0)))
        paths.append(path)
    return paths, fetched


def _delete_list(archive: AesZip, targets: set[str]) -> tuple[str, ...]:
    if DELETE_LIST not in archive:
        return ()
    text = archive.read(DELETE_LIST).decode("utf-8-sig", errors="replace")
    names: list[str] = []
    for line in text.splitlines():
        line = line.strip().replace("\\", "/")
        if not line:
            continue
        try:
            name = directdl.safe_relative_path(line)
        except directdl.DirectError:
            continue
        if name not in targets and name not in names:
            names.append(name)
    return tuple(names)


class _Applier:
    def __init__(
        self,
        archive: AesZip,
        root: Path,
        work: Path,
        entries: list[Mapping[str, Any]],
        *,
        changed: threading.Event | None,
        cancel: Any,
    ) -> None:
        self.archive = archive
        self.root = root
        self.work = work
        self.entries = entries
        self.changed = changed
        self.cancel = cancel
        self.outcome = Outcome()
        self.bases = self._bases()

    def _bases(self) -> set[str]:
        bases: set[str] = set()
        for entry in self.entries:
            for step in entry.get("patch") or ():
                if isinstance(step, Mapping) and isinstance(step.get("base_file"), str):
                    try:
                        bases.add(directdl.safe_relative_path(step["base_file"]))
                    except directdl.DirectError:
                        continue
        return bases

    def _target(self, rel: str) -> Path:
        return directdl._safe_destination_path(self.root, rel, directory=False)

    def _current(self, path: Path, size: int, md5: str) -> bool:
        return _regular_size(path) == size and _md5_of(path, self.cancel) == md5

    def run(self) -> Outcome:
        for entry in self.entries:
            if self.cancel is not None:
                self.cancel.raise_if_cancelled()
            name = entry.get("name")
            label = name if isinstance(name, str) else "?"
            steps = entry.get("patch")
            local = entry.get("local_path")
            if not steps and not local:
                continue  # unchanged in this version
            try:
                self._one(entry, steps, local)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - one file's problem is that file's only
                self.outcome.left.append(f"{label}: {exc}")
        return self.outcome

    def _one(self, entry: Mapping[str, Any], steps: Any, local: Any) -> None:
        rel = directdl.safe_relative_path(entry.get("name"))
        kind = entry.get("diffType")
        if kind != APPLIED_TYPE:
            raise PatchUnavailable(f"diffType {kind!r} is left to the full download")
        if rel in self.bases:
            raise PatchUnavailable("also a base of another diff")
        md5 = _md5_text(entry.get("md5"), rel)
        size = int(entry.get("size"))
        target = self._target(rel)
        if self._current(target, size, md5):
            self.outcome.already += 1
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        self._target(rel)  # nothing became a link while the folders were made
        if steps:
            self._diff(target, steps, md5)
            self.outcome.patched += 1
        else:
            self._whole(target, local, size, md5)
            self.outcome.whole += 1
        if self.changed is not None:
            self.changed.set()

    def _diff(self, target: Path, steps: Any, md5: str) -> None:
        if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], Mapping):
            raise PatchUnavailable("not a single-step diff")
        step = steps[0]
        base = self._target(directdl.safe_relative_path(step.get("base_file")))
        if _regular_size(base) != int(step.get("base_size")):
            raise PatchUnavailable("its base is missing or not the version the diff wants")
        member = DIFF_PREFIX + directdl.safe_relative_path(step.get("patch"))
        diff = self.work / "diff.tmp"
        try:
            got = self.archive.extract(member, diff, cancel=self.cancel)
            if got != int(step.get("patch_size")):
                raise PatchUnavailable("the diff has the wrong size")
            hpatch.apply(base, diff, target, new_md5=md5, cancel=self.cancel)
        finally:
            diff.unlink(missing_ok=True)

    def _whole(self, target: Path, local: Any, size: int, md5: str) -> None:
        member = directdl.safe_relative_path(local)
        staged = target.with_name(target.name + ".nadare-patch")
        staged.unlink(missing_ok=True)
        try:
            got = self.archive.extract(member, staged, cancel=self.cancel)
            if got != size or _md5_of(staged, self.cancel) != md5:
                raise PatchUnavailable("the new file does not match its md5")
            _fsync_file(staged)  # on disk before it replaces the live file (#2322)
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)


def work_folder(info: PatchInfo, root: Path) -> Path:
    """Validate the staging location before measuring or writing it."""
    if not (
        directdl.plain_version_name(info.from_version)
        and directdl.plain_version_name(info.to_version)
    ):
        raise PatchUnavailable("the patch's versions are not plain version names")
    if not all(_plain_file_name(part.path) for part in info.parts):
        raise PatchUnavailable("a patch part's name is not a plain file name")
    root = Path(root)
    try:
        directdl._check_work_dirs(root)  # a linked .nadare would move the work elsewhere (#2232)
    except directdl.DirectError as exc:
        raise PatchUnavailable(str(exc)) from exc
    work = root / directdl.STATE_DIR / WORK_DIR / f"{info.from_version}-{info.to_version}"
    _check_work_path(root, work)
    return work


def apply(
    info: PatchInfo,
    root: Path,
    *,
    fetch: Fetch,
    emit: Any = None,
    cancel: Any = None,
    changed: threading.Event | None = None,
    download: Download | None = None,
    free_bytes: Callable[[Path], int] | None = None,
) -> Outcome:
    """Patch the install at ``root`` from ``info.from_version`` to ``info.to_version``.

    Raises :class:`PatchUnavailable` when the patch cannot be used at all (nothing replaced
    in that case unless a file was already rebuilt and checked), and lets :class:`Cancelled`
    through with the downloaded parts kept, so the next run resumes. A rerun is safe: a target
    already matching its md5 is counted and left alone.
    """
    from .diskspace import free_bytes as disk_free

    root = Path(root)
    work = work_folder(info, root)
    entries = _load_list(info, fetch)
    try:
        _clear_work(root, keep=work)
        work.mkdir(parents=True, exist_ok=True)
        _check_work_path(root, work)
        paths, fetched = _download_parts(
            info,
            work,
            writes=_write_bytes(root, entries),
            download=download or directdl._download_remote,
            free_bytes=free_bytes or disk_free,
            emit=emit,
            cancel=cancel,
        )
        try:
            archive = AesZip(paths, info.password)
        except AesZipError as exc:
            raise PatchUnavailable(str(exc)) from None
        with archive:
            try:
                archive.check_password()
            except AesZipError as exc:
                raise PatchUnavailable(str(exc)) from None
            outcome = _Applier(archive, root, work, entries, changed=changed, cancel=cancel).run()
            targets = set()
            for entry in entries:
                try:
                    targets.add(directdl.safe_relative_path(entry.get("name")))
                except directdl.DirectError:
                    continue
            outcome.deletes = _delete_list(archive, targets)
        outcome.downloaded_bytes = fetched
    except Cancelled:
        raise  # the parts stay: the next update resumes them
    except PatchUnavailable:
        _clear_work(root)
        raise
    except Exception as exc:  # noqa: BLE001 - any other problem: the full download covers it
        _clear_work(root)
        raise PatchUnavailable(str(exc)) from None
    _clear_work(root)
    return outcome
