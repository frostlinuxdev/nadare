# SPDX-License-Identifier: GPL-3.0-or-later
"""doctor inside the Flatpak after #2400: only the 64-bit graphics package matters.

The 32-bit packages are no longer checked (Proton runs 32-bit programs in WoW64 mode), so the
doctor never mentions them. A missing 64-bit NVIDIA package still stops games.
"""

from __future__ import annotations

import argparse

from nadare import app
from nadare.core import flatpakgl, sandbox, umu
from nadare.core.config import Config

GL64 = "org.freedesktop.Platform.GL.nvidia-615-78-08"
WILL_NOT_START = "games will not start until the graphics package is installed"


def _doctor(monkeypatch, tmp_path, found, *, strict=False):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(umu, "managed", lambda: None)
    monkeypatch.setattr(flatpakgl, "problem", lambda: found)
    blockers: list[str] = []
    args = argparse.Namespace(strict=strict) if strict else None
    rc = app._doctor_report(Config.load(tmp_path / "config.json"), args, blockers)
    return rc, blockers


def test_doctor_says_games_will_not_start_without_the_64_bit_package(monkeypatch, tmp_path):
    found = flatpakgl.GlCheck(False, "The 64-bit package is missing.", GL64)
    _rc, blockers = _doctor(monkeypatch, tmp_path, found)
    assert WILL_NOT_START in blockers


def test_doctor_never_mentions_32_bit_packages(monkeypatch, tmp_path, capsys):
    _doctor(monkeypatch, tmp_path, None)
    out = capsys.readouterr().out
    assert "32-bit programs run in a slower" not in out
    assert "Compat.i386" not in out and "GL32" not in out
