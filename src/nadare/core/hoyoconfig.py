# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The installed version a HoYo game records in its own ``config.ini`` (#1975).

The publisher's launcher writes ``[general] game_version=5.2.0`` next to the game. An install
that Nadare imported has no ``.nadare-version.json``, so this is the only local source of its
version. Read only, never written: the file belongs to the game.
"""

from __future__ import annotations

import configparser
import os
import re
import stat
from pathlib import Path

CONFIG_NAME = "config.ini"
#: The real file is a few hundred bytes; anything this large is not it.
MAX_BYTES = 64 * 1024
#: Dotted numbers only ("5.2.0"), at most 4 parts of up to 6 digits.
_VERSION_RE = re.compile(r"\A\d{1,6}(?:\.\d{1,6}){1,3}\Z")


def read_game_version(install_dir: Path | str | None) -> str | None:
    """``game_version`` from ``install_dir/config.ini``, or ``None`` if absent or unusable.

    A symlink, a directory, an oversized or undecodable file, a duplicate section or key,
    or a value that is not a plain dotted version all give ``None``.
    """
    if not install_dir:
        return None
    path = Path(install_dir) / CONFIG_NAME
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return None
        raw = os.read(fd, MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        return None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    try:
        parser.read_string(text)
        value = parser.get("general", "game_version", fallback="")
    except (configparser.Error, ValueError):
        return None
    value = value.strip()
    return value if _VERSION_RE.match(value) else None


__all__ = ["CONFIG_NAME", "MAX_BYTES", "read_game_version"]
