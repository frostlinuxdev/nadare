# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared fake-AppImage fixture helpers for self-update tests."""

from __future__ import annotations

from pathlib import Path

from nadare.core import selfupdate

#: Minimal ELF header with AppImage type-2 magic (``AI\x02`` at offset 8).
APPIMAGE_MAGIC = b"\x7fELF\x02\x01\x01\x00AI\x02\x00\x00\x00\x00\x00"
#: Ancestor of ``nadare.core.selfupdate`` used as ``APPDIR`` in unit tests.
TEST_APPDIR = str(Path(selfupdate.__file__).resolve().parents[3])


def make_appimage(path: Path, body: bytes = b"old") -> Path:
    """Write a minimal type-2 AppImage file at ``path`` and mark it executable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(APPIMAGE_MAGIC + body)
    path.chmod(0o755)
    return path


def appimage_env(path: Path, **extra: str) -> dict[str, str]:
    """Return an environment mapping for running ``path`` as an AppImage."""
    return {"APPIMAGE": str(path), "APPDIR": TEST_APPDIR, **extra}
