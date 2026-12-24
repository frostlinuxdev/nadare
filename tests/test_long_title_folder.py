# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game folder made from a very long title still fits a file system's name limit."""

from __future__ import annotations

import pytest

from nadare.core import libraries


@pytest.mark.parametrize("title", ["x" * 300, "あ" * 100, "🎮" * 90, "ab " * 120])
def test_a_long_title_gives_a_folder_that_can_be_made(tmp_path, title):
    name = libraries.game_folder_name(title)
    # Room for the " (2)" and the working names a move puts round it.
    (tmp_path / f".{name}.nadare-0123456789abcdef.partial").mkdir()
    assert name == name.strip(" .")
    assert title.startswith(name)


def test_an_ordinary_title_is_unchanged():
    assert libraries.game_folder_name("Wuthering Waves: Beta?") == "Wuthering Waves Beta"
    assert libraries.game_folder_name("y" * 200) == "y" * 200
    # A title kept from a damaged config never stops the page that shows the folder.
    assert libraries.game_folder_name("a\ud800b") == "a\ud800b"
