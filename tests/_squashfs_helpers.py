# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in AppImages with a real SquashFS payload (#2322 security 8).

The payloads in ``fixtures/squashfs`` were made with ``mksquashfs``; each holds
``usr/bin/sq.version`` as osu! ships it. ``gzip`` = 2026.1115.0-lazer, ``gzip-next`` =
2026.1201.0-lazer.
"""

from __future__ import annotations

import struct
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "squashfs"
FIRST, NEXT = "2026.1115.0-lazer", "2026.1201.0-lazer"


def fake_appimage(path: Path, payload: str = "gzip") -> Path:
    """An ELF64 runtime stand-in followed by ``payload``, laid out like a type-2 AppImage."""
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[4] = 2  # 64-bit
    header[5] = 1  # little-endian
    struct.pack_into("<Q", header, 0x28, 64)  # section headers right after the header
    struct.pack_into("<HH", header, 0x3A, 64, 2)  # two 64-byte section headers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header) + b"\0" * 128 + (FIXTURES / f"{payload}.sqfs").read_bytes())
    path.chmod(0o755)
    return path
