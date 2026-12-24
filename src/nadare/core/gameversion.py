# SPDX-License-Identifier: GPL-3.0-or-later
"""Read and compare the versions a game records and publishes.

The install record (``.nadare-version.json``) is shared by status, the support report and
Find games; CZN keeps its version in the game's UPF instead. Keeping the readers and the
``+client-`` comparison here means every surface answers with the same version rule.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from . import atomicfile

#: Files an install leaves in its install folder. Core cannot import a backend's constants
#: (tests/test_layering.py), so they live here and the backends import them.
VERSION_FILE = ".nadare-version.json"
INCOMPLETE_MARKER = ".nadare-install-incomplete"
VERSION_MAX_BYTES = 64 * 1024
#: CZN's UPF is a short JSON record; anything larger is not one.
UPF_MAX_BYTES = 1024 * 1024

#: CZN's version record: the UPF has no file extension and its service name is fixed.
CZN_GAME_SUBDIR = Path("drive_c/ProgramData/Smilegate/Games/ChaosZeroNightmare")
CZN_SERVICE = "STOVE_CHAOSZERO"


def marker_present(marker: Path) -> bool:
    """Any entry at the marker path blocks discovery, including a dangling link."""
    return os.path.lexists(marker)


def read_upf(path: Path) -> Any:
    """Chaos Zero Nightmare's version file; a link, a pipe or a huge file raises ``OSError``."""
    return json.loads(atomicfile.read_regular_text(path, max_bytes=UPF_MAX_BYTES, whole=True))


def _read_small(path: Path, limit: int) -> bytes | None:
    """A regular file's bytes, or ``None`` for a link, FIFO, device, missing or oversized file.

    The game and the player can write these folders: a FIFO would block a plain read, a link
    could point anywhere, and a huge file would be read whole (audit 11-30 P04 F5, #2015).
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, TypeError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return raw if len(raw) <= limit else None


def read_version_record(install_dir: Path | str | None) -> dict[str, Any] | None:
    """The install's version record, or ``None`` when absent/unreadable/malformed."""
    if install_dir is None:
        return None
    try:
        raw = _read_small(Path(install_dir) / VERSION_FILE, VERSION_MAX_BYTES)
    except (TypeError, ValueError):
        return None
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def read_install_version(install_dir: Path | str | None) -> str | None:
    """The version recorded by the last successful direct sync, or ``None``."""
    data = read_version_record(install_dir)
    value = data.get("version") if data else None
    return value if isinstance(value, str) and value else None


def read_czn_version(prefix: Path | str | None) -> str | None:
    """CZN's installed version from its UPF, the same field its status shows."""
    if prefix is None:
        return None
    try:
        upf = (
            Path(prefix)
            / CZN_GAME_SUBDIR
            / "combinedata_manifest"
            / f"GameManifest_{CZN_SERVICE}.upf"
        )
        raw = _read_small(upf, UPF_MAX_BYTES)
        if raw is None:
            return None
        data = json.loads(raw.decode("utf-8"))
        value = int(data["local_version"])
    except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError, RecursionError):
        return None
    return str(value)


def versions_equal(recorded: object, current: str) -> bool:
    """Whether an install recorded at ``recorded`` is current for ``current``.

    A plan version may carry a ``+client-<version>`` suffix that older installs never recorded
    (#866). The archive's URL, which names that client version, is compared separately, so a
    record made before the suffix existed still counts when everything else matches.
    """
    if recorded == current:
        return True
    base, sep, _client = current.partition("+client-")
    return bool(sep) and recorded == base


#: The build number some publishers add: ``1.8 (18001)``.
_BUILD = re.compile(r"\s*\((\d{1,12})\)$")


def _split_build(version: object) -> tuple[object, int | None]:
    """``("1.8", 18001)`` for ``1.8 (18001)``; the version itself and ``None`` without a build."""
    found = _BUILD.search(version.strip()) if isinstance(version, str) else None
    if found is None:
        return version, None
    return version.strip()[: found.start()], int(found.group(1))


def base_version(version: object) -> tuple[int, ...] | None:
    """The plain dotted number before any ``+suffix`` (``v3.8.0+hd-3.8.1`` -> ``(3, 8, 0)``)."""
    if not isinstance(version, str):
        return None
    base = version.strip().partition("+")[0].strip()
    if base[:1] in ("v", "V"):
        base = base[1:]
    parts = base.split(".")
    if not base or not all(part.isdigit() for part in parts):
        return None
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def version_older(candidate: object, installed: object) -> bool:
    """Whether ``candidate`` is certainly an older version than ``installed`` (#1960).

    Only plain dotted numbers are compared (a ``+suffix`` is ignored, so ``3.8.0+hd-3.8.1``
    counts as 3.8.0). The same number with a build behind it (``1.8 (18001)``) is ordered by
    that build. Anything else, or the same base, is ``False``: an unreadable version is never
    taken for a downgrade.
    """
    candidate, old_build = _split_build(candidate)
    installed, new_build = _split_build(installed)
    old, new = base_version(candidate), base_version(installed)
    if old is None or new is None:
        return False
    if old == new:
        return old_build is not None and new_build is not None and old_build < new_build
    return old < new


__all__ = [
    "CZN_GAME_SUBDIR",
    "CZN_SERVICE",
    "INCOMPLETE_MARKER",
    "VERSION_FILE",
    "VERSION_MAX_BYTES",
    "base_version",
    "marker_present",
    "read_czn_version",
    "read_install_version",
    "read_version_record",
    "version_older",
    "versions_equal",
]
