# SPDX-License-Identifier: GPL-3.0-or-later
"""Locate the integrity-pinned bundled 7-Zip, or a system one when Nadare ships none.

The bundled build is digest-checked and has no RAR code, so it comes first; a ``7z`` on PATH is
unchecked and is only used when no bundled build is present or its digest does not match
(audit 11-30 P03 F7, #2015). The AppImage and the Flatpak (which stages the AppImage's files)
ship it; a source checkout has it only after ``scripts/fetch_7zip.sh``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import paths, process

log = logging.getLogger(__name__)

BUNDLED = Path(__file__).parents[1] / "assets" / "7zzs"
_SYSTEM_NAMES = ("7z", "7zz", "7za")
#: ``scripts/fetch_7zip.sh`` builds 7-Zip 26.05 from source without the RAR code (#1227 F5); the
#: build is reproducible, so this pins its output.
BUNDLED_SHA256 = "3f1e45055d0d547f39f63fcfbb07ef086545db2c09f74de57b8c580688a8132a"


def _digest(path: Path) -> str | None:
    try:
        value = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                value.update(block)
        return value.hexdigest()
    except OSError:
        return None


def describe(
    *, which: Callable[[str], str | None] | None = None, bundled: Path | None = None
) -> tuple[str, str | None]:
    """Where :func:`find` would get 7-Zip, without running or copying anything.

    Returns ``("system", path)``, ``("bundled", path)`` (digest-verified) or ``("missing", None)``.
    """
    lookup = shutil.which if which is None else which
    source = Path(BUNDLED if bundled is None else bundled)
    if _digest(source) == BUNDLED_SHA256:
        return "bundled", str(source)
    system = _on_path(lookup)
    return ("system", system) if system else ("missing", None)


def _on_path(which: Callable[[str], str | None]) -> str | None:
    for name in _SYSTEM_NAMES:
        candidate = which(name)
        if candidate:
            return candidate
    return None


def find(
    *,
    which: Callable[[str], str | None] = shutil.which,
    bundled: Path | None = None,
    expected_sha256: str = BUNDLED_SHA256,
    cache_dir: Callable[[], Path] = paths.cache_dir,
    run: Callable[..., object] = subprocess.run,
) -> str | None:
    """Return the verified bundled 7-Zip, else a system one, else ``None``.

    ``bundled`` defaults to :data:`BUNDLED`, read at call time so tests can redirect it.
    """
    source = Path(BUNDLED if bundled is None else bundled)
    if _digest(source) == expected_sha256:
        try:
            usable = _usable_bundled(source, expected_sha256, cache_dir, run)
        except OSError:
            log.debug("7-Zip: the bundled build could not be prepared", exc_info=True)
            usable = None
        if usable:
            return usable
    return _on_path(which)


def _runs(binary: Path, run: Callable[..., object]) -> bool:
    """Whether ``binary`` starts at all (a noexec mount refuses it)."""
    try:
        run(
            [str(binary), "-h"],
            env=process.child_environ(),
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _usable_bundled(
    source: Path,
    expected_sha256: str,
    cache_dir: Callable[[], Path],
    run: Callable[..., object],
) -> str | None:
    """The verified ``source`` itself when it runs, else a verified copy in the cache."""
    try:
        if source.stat().st_mode & 0o111 and _runs(source, run):
            return str(source)
    except OSError:
        pass

    destination = Path(cache_dir()) / "bin" / f"7zzs-{expected_sha256[:12]}"
    if _digest(destination) == expected_sha256:
        # A cache on a noexec drive holds a copy that cannot run either (#2260).
        return str(destination) if _runs(destination, run) else None
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=destination.name + ".", dir=destination.parent)
    os.close(fd)
    temporary = Path(temp_name)
    try:
        shutil.copyfile(source, temporary)
        temporary.chmod(0o755)
        if _digest(temporary) != expected_sha256:
            return None
        os.replace(temporary, destination)
        if _digest(destination) != expected_sha256:
            destination.unlink(missing_ok=True)
            return None
        return str(destination) if _runs(destination, run) else None
    finally:
        temporary.unlink(missing_ok=True)
