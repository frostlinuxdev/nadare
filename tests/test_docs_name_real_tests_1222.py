# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The guides send people to test files by name: each of them has to exist."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Files the backend guide tells the reader to create.
_EXAMPLES = {"test_mygame.py"}


def test_every_test_file_a_guide_names_exists():
    missing = []
    guides = [ROOT / "tests" / "README.md", *(ROOT / "docs").glob("*.md")]
    testing = ROOT / "TESTING.md"
    if testing.exists():  # not part of the public source
        guides.append(testing)
    for guide in guides:
        for name in re.findall(r"\btest_\w+\.py\b", guide.read_text(encoding="utf-8")):
            if name not in _EXAMPLES and not (ROOT / "tests" / name).exists():
                missing.append(f"{guide.relative_to(ROOT)}: {name}")
    assert not missing
