# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Which kind of Nadare install last started a game's Wine prefix (#2287).

The Kuro SDK (Wuthering Waves, Punishing: Gray Raven) drops its saved sign-in when one prefix
is started from the Flatpak and then from the AppImage or a native build: Wine reports a
different machine in the two environments. Nadare cannot keep the sign-in across that switch,
so a launch records the install kind in the prefix and says so when the other kind started it
last. The record is advisory: any error reading or writing it is ignored.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .. import __version__
from . import sandbox

#: Kept in the prefix root, next to ``drive_c``.
RECORD_NAME = ".nadare-owner.json"

_NAMES = {"flatpak": "the Nadare Flatpak", "host": "the AppImage or native Nadare"}


def install_kind() -> str:
    """``flatpak`` inside the Flatpak, else ``host`` (AppImage and native builds share one)."""
    return "flatpak" if sandbox.in_flatpak() else "host"


def _read(path: Path) -> dict | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(prefix: Path, path: Path, record: dict) -> None:
    try:
        if path.is_symlink():
            return
        fd, temporary = tempfile.mkstemp(prefix=".nadare-owner.", dir=prefix)
    except OSError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def check_and_record(
    prefix: Path, *, kind: str | None = None, version: str | None = None
) -> str | None:
    """Record this install as the prefix's owner; return a warning when the other kind of
    install started it last, else ``None``. A missing prefix is left alone."""
    prefix = Path(prefix)
    if not prefix.is_dir():
        return None
    kind = kind or install_kind()
    version = version or __version__
    path = prefix / RECORD_NAME
    previous = _read(path)
    _write(prefix, path, {"kind": kind, "version": version})
    if not previous or previous.get("kind") not in _NAMES or previous.get("kind") == kind:
        return None
    other = _NAMES[previous["kind"]]
    other_version = str(previous.get("version") or "unknown version")
    return (
        f"This game was last started by {other} ({other_version}), with the same game files. "
        "Some games (Wuthering Waves, Punishing: Gray Raven) sign you out when the Flatpak "
        "and the AppImage take turns; play each game from one of them."
    )


__all__ = ["RECORD_NAME", "check_and_record", "install_kind"]
