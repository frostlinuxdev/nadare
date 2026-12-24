# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game added by hand starts in its own folder, as it does from a Windows shortcut."""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends.wine import WineBackend


@pytest.mark.parametrize("exe", ["Game.exe", "bin/Game.exe"])
def test_the_game_starts_in_the_folder_of_its_executable(tmp_path, monkeypatch, exe):
    game = tmp_path / "My Game"
    target = write_exe(game / exe)
    seen = tmp_path / "seen.txt"
    wine = write_exe(tmp_path / "wine" / "wine", f'#!/bin/sh\npwd -P > "{seen}"\n')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    ctx = make_context(
        tmp_path,
        "wine",
        {
            "install_dir": str(game),
            "exe_name": exe,
            "wine_binary": str(wine),
            "prefix": str(tmp_path / "prefix"),
        },
    )

    assert WineBackend(ctx).launch() == 0

    assert Path(seen.read_text().strip()) == target.parent.resolve()
