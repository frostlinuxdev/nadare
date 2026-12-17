# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace: the graphics API value in the game's own ``Engine.ini`` (#2440).

The publisher's launcher starts the game without an API switch, so ``-dx11``/``-dx12`` only
reach the game when Nadare starts it. The game reads ``DefaultGraphicsRHI`` from
``SilverPalace/Saved/Config/WindowsClient/Engine.ini`` (inside the game folder, not the
prefix) on every start, and keeps the value when it rewrites the file at exit.

The file belongs to the game, so this module changes that one value and nothing else, and
only when the file has exactly the shape the game wrote at 1.0.1.0: plain text, one
``[/Script/WindowsTargetPlatform.WindowsTargetSettings]`` section, one
``DefaultGraphicsRHI=<known value>`` line in it. Any other shape (a future game version, a
hand edit, a link, another encoding) is left alone and reported, never "repaired". The new
file is written next to the old one and moved over it in one step, only if the old file did
not change meanwhile; line endings and every other byte stay as they were.
"""

from __future__ import annotations

import fcntl
import io
import os
import re
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

#: The file, under the game folder.
ENGINE_INI = ("SilverPalace", "Saved", "Config", "WindowsClient", "Engine.ini")

#: The section that holds the value.
SECTION = b"[/Script/WindowsTargetPlatform.WindowsTargetSettings]"

#: The values Unreal Engine knows for ``DefaultGraphicsRHI``; any other is left alone.
VALUES = (
    "DefaultGraphicsRHI_Default",
    "DefaultGraphicsRHI_DX11",
    "DefaultGraphicsRHI_DX12",
    "DefaultGraphicsRHI_Vulkan",
)

#: The Graphics API setting's choices and the value each writes.
CHOICE_VALUES = {"dx11": "DefaultGraphicsRHI_DX11", "dx12": "DefaultGraphicsRHI_DX12"}

#: Profile key: the value found before Nadare's first change and the value it wrote, so
#: going back to Automatic can put the game's own value back.
RESTORE_KEY = "silverpalace_engine_rhi"

#: A larger file is left alone (the game's is about 2 MB).
MAX_BYTES = 16 * 1024 * 1024

# Any line that sets the key, in any form Unreal reads (array prefixes, spaces, any case).
_ANY_KEY = re.compile(rb"\s*(?:[+\-.!@*]\s*)?DefaultGraphicsRHI\b", re.IGNORECASE)
# The one form this module edits.
_EXACT = re.compile(rb"DefaultGraphicsRHI=([A-Za-z0-9_]*)")


@dataclass(frozen=True)
class Outcome:
    """``changed``, ``unchanged`` or ``skipped`` (with ``reason``); ``found`` = value before."""

    status: str
    found: str | None = None
    reason: str = ""


class _Skip(Exception):
    """The file is not one this module edits."""


@dataclass(frozen=True)
class _Read:
    raw: bytes
    mode: int
    stamp: tuple[int, int, int, int, int]


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _folder(install_dir: Path | str) -> Iterator[int]:
    """Pin each directory below the selected install, including during cleanup."""
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(install_dir, flags)
    try:
        for part in ENGINE_INI[:-1]:
            parent = fd
            fd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
        yield fd
    finally:
        os.close(fd)


def _read(folder: int, name: str = ENGINE_INI[-1]) -> _Read:
    """Only an ordinary, single-link file of the expected size."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Skip("Engine.ini is not a regular file or has other links")
        if info.st_uid != os.geteuid() or not info.st_mode & stat.S_IWUSR:
            raise _Skip("Engine.ini belongs to another user or is read-only")
        if info.st_size > MAX_BYTES:
            raise _Skip("Engine.ini is larger than expected")
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
            if sum(map(len, chunks)) > MAX_BYTES:
                raise _Skip("Engine.ini is larger than expected")
        raw = b"".join(chunks)
        if len(raw) != info.st_size:
            raise _Skip("Engine.ini changed size while reading")
    finally:
        os.close(fd)
    return _Read(raw, stat.S_IMODE(info.st_mode), _stamp(info))


def _locate(raw: bytes) -> tuple[int, int, str]:
    """Byte range of the one editable value, and its current text."""
    bom = b"\xef\xbb\xbf"
    unexpected = re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)", raw)
    if unexpected or bom in raw.removeprefix(bom):
        raise _Skip("Engine.ini is not a plain text file with expected line endings")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _Skip("Engine.ini is not a plain text file") from None

    sections = 0
    in_target = continued = False
    match = None
    stream = io.BytesIO(raw)
    stream.seek(len(bom) if raw.startswith(bom) else 0)
    for line in stream:
        body = line.removesuffix(b"\n").removesuffix(b"\r")
        stripped = body.strip()
        if stripped.startswith(b"["):
            if continued or not re.fullmatch(rb"\[[^\[\]]+\]", stripped):
                raise _Skip("unexpected section header in Engine.ini")
            in_target = stripped == SECTION
            if stripped[1:-1].strip().lower() == SECTION[1:-1].lower():
                if not in_target:
                    raise _Skip("unexpected spelling of the WindowsTargetSettings section")
                sections += 1
        elif _ANY_KEY.match(body):
            if match is not None:
                raise _Skip("more than one DefaultGraphicsRHI line in Engine.ini")
            if not in_target or continued:
                raise _Skip("DefaultGraphicsRHI is outside the expected section or continued")
            match = _EXACT.fullmatch(body)
            if match is None:
                raise _Skip("the DefaultGraphicsRHI line has a form Nadare does not edit")
            start = stream.tell() - len(line) + match.start(1)
        continued = stripped.endswith(b"\\")
    if match is None:
        raise _Skip("no DefaultGraphicsRHI line in Engine.ini")
    if sections != 1:
        raise _Skip("the WindowsTargetSettings section is missing or appears more than once")
    value = match.group(1).decode("ascii")
    if value not in VALUES:
        raise _Skip(f"unknown value {value[:64]!r} for DefaultGraphicsRHI")
    return start, start + len(value), value


def read_rhi(install_dir: Path | str | None) -> str | None:
    """The game's DefaultGraphicsRHI value, or None if the file is unsuitable."""
    if not install_dir:
        return None
    try:
        with _folder(install_dir) as folder:
            return _locate(_read(folder).raw)[2]
    except (_Skip, OSError):
        return None


def _write_temp(folder: int, data: bytes, mode: int) -> str:
    """Create the sibling exclusively and catch delayed errors from close, too."""
    name = f".Engine.ini.{uuid.uuid4().hex}.nadare"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise _Skip("could not finish writing Engine.ini")
                view = view[written:]
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        os.unlink(name, dir_fd=folder)
        raise
    return name


def set_rhi(install_dir: Path | str, value: str, *, expected: str | None = None) -> Outcome:
    """Change one known value. A restore only applies while the expected value is present."""
    if value not in VALUES:
        raise ValueError(f"not a DefaultGraphicsRHI value: {value!r}")
    found = None
    try:
        with _folder(install_dir) as folder:
            # Cooperating writers lock the directory: replacing the file changes its inode.
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = _read(folder)
            start, end, found = _locate(before.raw)
            if found == value or (expected is not None and found != expected):
                return Outcome("unchanged", found=found)
            data = before.raw[:start] + value.encode("ascii") + before.raw[end:]
            temp = _write_temp(folder, data, before.mode)
            try:
                copy = _read(folder, temp)
                if copy.raw != data:
                    raise _Skip("the temporary copy of Engine.ini changed")
                # Reopen from the install in case the game moved or replaced a folder.
                with _folder(install_dir) as current:
                    if _read(current) != before:
                        raise _Skip("Engine.ini changed while Nadare was editing it")
                # Either name can change during a multi-megabyte read.
                for name, checked in ((temp, copy), (ENGINE_INI[-1], before)):
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                    if _stamp(info) != checked.stamp:
                        raise _Skip("Engine.ini or its temporary copy changed")
                os.replace(temp, ENGINE_INI[-1], src_dir_fd=folder, dst_dir_fd=folder)
            except BaseException:
                with suppress(OSError):
                    os.unlink(temp, dir_fd=folder)
                raise
            with suppress(OSError):
                os.fsync(folder)
    except _Skip as exc:
        return Outcome("skipped", found=found, reason=str(exc))
    except FileNotFoundError:
        reason = "Engine.ini not found. The choice applies after the game's first run"
        return Outcome("skipped", found=found, reason=reason)
    except OSError as exc:
        return Outcome("skipped", found=found, reason=f"could not edit Engine.ini: {exc}")
    return Outcome("changed", found=found)


__all__ = [
    "CHOICE_VALUES",
    "ENGINE_INI",
    "MAX_BYTES",
    "RESTORE_KEY",
    "SECTION",
    "VALUES",
    "Outcome",
    "read_rhi",
    "set_rhi",
]
