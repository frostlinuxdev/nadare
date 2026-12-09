# SPDX-License-Identifier: GPL-3.0-or-later
"""#2352: the desktop entry lists one main category, Game.

``Game;Utility;`` named two main categories; desktop-file-validate warns that menus may then show
Nadare twice, and the AppImage catalog runs that check on every listed AppImage.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DESKTOP = REPO / "packaging" / "nadare.desktop"


def test_the_desktop_entry_is_a_game_only():
    text = DESKTOP.read_text(encoding="utf-8")
    assert re.findall(r"^Categories=.*$", text, re.M) == ["Categories=Game;"]


@pytest.mark.skipif(shutil.which("desktop-file-validate") is None,
                    reason="desktop-file-validate is not installed")
def test_desktop_file_validate_says_nothing():
    run = subprocess.run(["desktop-file-validate", str(DESKTOP)], capture_output=True, text=True)
    assert run.returncode == 0 and (run.stdout + run.stderr).strip() == "", run.stdout + run.stderr
