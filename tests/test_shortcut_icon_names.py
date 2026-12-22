# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Two games whose names become the same file name each keep an icon of their own."""

from __future__ import annotations

import pytest

from nadare.core import gameicons


@pytest.fixture(autouse=True)
def art(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(gameicons, "source_image", lambda data: data["art"])
    monkeypatch.setattr(gameicons, "_render", lambda source: source)


@pytest.mark.parametrize("names", [("原神", "崩壊"), ("My Game", "my-game"), ("a b", "a_b")])
def test_names_that_look_alike_do_not_share_an_icon(names):
    first, second = names
    one = gameicons.write(first, {"art": b"one"})
    two = gameicons.write(second, {"art": b"two"})
    assert one.read_bytes() == b"one"
    assert gameicons.existing(second) == two
    gameicons.remove(first)
    assert not one.exists()
    assert two.read_bytes() == b"two"


def test_a_plain_name_keeps_its_file_name():
    assert gameicons.icon_file("wuwa-2").name == "nadare-wuwa-2.png"


def test_an_icon_made_under_the_older_name_is_still_found_and_removed():
    old = gameicons.icon_dir() / "nadare-my-game.png"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    assert gameicons.existing("My Game") == old
    assert gameicons.remove("My Game")
    assert not old.exists()
