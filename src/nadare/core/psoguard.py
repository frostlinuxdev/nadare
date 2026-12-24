# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Keep a game's shader (pipeline) cache from being lost to a cut-short save (#1421).

Arknights: Endfield compiles its Vulkan pipelines for minutes the first time and keeps them in
``vulkan_pso_cache.bin`` (Unity's 32-byte header, then the driver's ``VkPipelineCache`` with the
GPU vendor, device and ``pipelineCacheUUID``). On 2026-11-15 a 38 s session that still ended with
exit 0 left a 1 MB file over the 189 MB one; the next start rejected it and compiled everything
again. Nadare cannot change how the game saves, so it keeps a copy:

* after a session that changed the cache, a sane cache is copied to the profile's data folder
  (outside the prefix, so a rebuilt prefix keeps it);
* when the cache shrank below half of that copy while the GPU, device and driver identity stayed
  the same, the save was cut short: the copy goes back. A new driver or GPU changes the identity,
  and then a smaller fresh cache is right;
* when that happens again and again, the game does not accept the copy any more (an update of the
  game can do that): after :data:`MAX_RETURNS` returns in a row the game's own file is kept;
* when the cache is missing at Play and a copy exists, the copy goes back.

Copies are written to a temporary file, synced and renamed, so either the whole copy is there or
the old one is. Links are never followed. Nothing here may break a launch: errors are logged.
"""

from __future__ import annotations

import logging
import os
import struct
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import atomicfile, diskspace

log = logging.getLogger("nadare.psoguard")

#: A kept copy smaller than this is never put back: shrinking is ordinary churn there.
MIN_KEPT_BYTES = 16 * 1024 * 1024
#: A cache that shrank below this share of the kept copy was cut short (same identity).
SHRINK_RATIO = 0.5
#: How often in a row the copy goes back before the game's smaller file is taken as right.
MAX_RETURNS = 2
#: Counts the returns in a row, beside the kept copy (``relink.CACHE_FILES`` moves it along).
RETURNS_SUFFIX = ".returned"

_UNITY_HEADER = 32
_VULKAN_HEADER = struct.Struct("<4I16s")  # headerSize, headerVersion, vendorID, deviceID, UUID


def wine_user_dir(prefix: Path) -> Path:
    """``drive_c/users/steamuser`` (Proton), else the prefix's one real user folder."""
    users = prefix / "drive_c" / "users"
    proton = users / "steamuser"
    if proton.is_dir() and not proton.is_symlink():
        return proton
    try:
        for entry in sorted(users.iterdir()):
            if entry.is_dir() and not entry.is_symlink() and entry.name != "Public":
                return entry
    except OSError:
        pass
    return proton


def endfield_cache(prefix: Path) -> Path:
    """Where Endfield keeps its pipeline cache inside ``prefix``."""
    return (
        wine_user_dir(prefix)
        / "AppData"
        / "LocalLow"
        / "Gryphline"
        / "Endfield"
        / "vulkan_pso_cache.bin"
    )


@dataclass(frozen=True)
class Stamp:
    size: int
    mtime_ns: int
    #: Vendor, device and pipelineCacheUUID from the Vulkan header; ``None`` for another shape.
    identity: bytes | None


def _identity(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(_UNITY_HEADER + _VULKAN_HEADER.size)
    except OSError:
        return None
    if len(head) < _UNITY_HEADER + _VULKAN_HEADER.size:
        return None
    size, version, _vendor, _device, _uuid = _VULKAN_HEADER.unpack_from(head, _UNITY_HEADER)
    if size != _VULKAN_HEADER.size or version != 1:
        return None
    return head[_UNITY_HEADER + 8 :]  # vendor + device + UUID


def stamp(path: Path) -> Stamp | None:
    """Size, time and identity of a regular file (a link is never read)."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    return Stamp(info.st_size, info.st_mtime_ns, _identity(path))


def _copy_into(source: Path, destination: Path) -> None:
    """Copy ``source`` over ``destination`` whole or not at all (temp file, fsync, rename)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    # A game can write in its prefix: a name it could guess might be a link it made (#2723).
    fd, name = tempfile.mkstemp(
        prefix=f".{destination.name}.nadare-", suffix=".tmp", dir=destination.parent
    )
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as writer, open(source, "rb") as reader:
            while True:
                chunk = reader.read(4 * 1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(temp, destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    try:
        fd = os.open(destination.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _cut_short(now: Stamp, kept: Stamp | None) -> bool:
    return (
        kept is not None
        and kept.size >= MIN_KEPT_BYTES
        and now.size < kept.size * SHRINK_RATIO
        and now.identity is not None
        and now.identity == kept.identity
    )


class Guard:
    """One Play: :meth:`before` ahead of the game, :meth:`after` once it has ended."""

    def __init__(
        self,
        cache: Path,
        backup_dir: Path,
        say: Callable[[str], None],
        *,
        home: Path | None = None,
        prefix: Path | None = None,
    ) -> None:
        """``home``: a missing cache is put back only when this folder exists (the prefix's
        Wine user folder): never into a prefix Proton has not set up yet.

        ``prefix``: nothing is put back through a linked folder below it."""
        self.cache = cache
        self.home = home
        self.prefix = prefix
        self.kept = backup_dir / cache.name
        self._returns = backup_dir / f"{cache.name}{RETURNS_SUFFIX}"
        self._say = say
        self._before: Stamp | None = None

    def _sweep_temps(self) -> None:
        try:
            entries = list(self.kept.parent.iterdir())
        except OSError:
            return
        prefix = f".{self.kept.name}.nadare-"
        for entry in entries:
            if entry.name.startswith(prefix) and entry.name.endswith(".tmp"):
                entry.unlink(missing_ok=True)

    def _put_back(self) -> None:
        if self.prefix is not None:
            atomicfile.refuse_links(self.cache, self.prefix)
        _copy_into(self.kept, self.cache)

    def _returned(self) -> int:
        """How often in a row the copy went back after a session."""
        try:
            return int(atomicfile.read_regular_text(self._returns, max_bytes=16))
        except (OSError, ValueError):
            return 0

    def before(self) -> None:
        try:
            self._sweep_temps()
            kept = stamp(self.kept)
            ready = self.home is None or (self.home.is_dir() and not self.home.is_symlink())
            if kept is not None and ready and not os.path.lexists(self.cache):
                self._put_back()
                self._say(
                    "shader cache: put the last good copy back "
                    f"({diskspace.human_size(kept.size)}), so the game skips its long warm-up"
                )
            self._before = stamp(self.cache)
        except OSError:
            log.warning("shader cache check before Play failed", exc_info=True)

    def after(self) -> None:
        try:
            now = stamp(self.cache)
            if now is None:
                return  # a link or folder where the file should be
            if now == self._before:
                self._returns.unlink(missing_ok=True)  # the game left the copy as it was
                return
            kept = stamp(self.kept)
            returned = self._returned()
            if kept is not None and _cut_short(now, kept) and returned < MAX_RETURNS:
                self._put_back()
                atomicfile.write(self._returns, str(returned + 1))
                self._say(
                    f"shader cache: the game's save was cut short "
                    f"({diskspace.human_size(now.size)}, was {diskspace.human_size(kept.size)}); "
                    "put the last good copy back, so the next start skips the long warm-up"
                )
                return
            if now.identity is None:
                return  # not a shape we know: keep the old copy, never judge this one
            if os.path.islink(self.kept):
                self.kept.unlink()
            _copy_into(self.cache, self.kept)
            self._returns.unlink(missing_ok=True)
        except OSError:
            log.warning("shader cache check after Play failed", exc_info=True)


__all__ = ["Guard", "Stamp", "endfield_cache", "stamp", "wine_user_dir"]
