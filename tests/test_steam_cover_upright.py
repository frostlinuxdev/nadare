# SPDX-License-Identifier: GPL-3.0-or-later
"""A wide cover cached for a Steam game gives way to Steam's upright one."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
from PyQt6.QtGui import QImage

from nadare.core import artindex, artwork, imagecodec
from nadare.qtbridge.images import QtImageCodec

GAME = {"backend": "steam-3557620"}
UPRIGHT = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/3557620/a/c.jpg"


def _png(width: int, height: int) -> bytes:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(0x336699)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


@pytest.fixture
def cache(monkeypatch, tmp_path):
    """The game's cached cover, and the Steam answers the test sets."""
    covers = tmp_path / "covers"
    covers.mkdir()
    monkeypatch.setattr(imagecodec, "_codec", QtImageCodec())
    monkeypatch.setattr(artwork, "cache_dir", lambda: covers)
    monkeypatch.setattr(artwork, "_index_art", lambda *a, **k: None)
    monkeypatch.setattr(artwork, "_upright_tried", set())
    artindex.reset()
    state = {"assets": {"library_capsule_2x": UPRIGHT}, "body": _png(60, 90), "asked": 0}

    def assets(_appid):
        state["asked"] += 1
        return state["assets"]

    monkeypatch.setattr(artwork, "steam_library_assets", assets)

    def download(url, **_kwargs):
        if state["body"] is None:
            raise OSError("offline")
        return state["body"], "png"

    monkeypatch.setattr(artwork, "_download", download)
    state["cover"] = covers / f"{artwork.slug(GAME, 'Blue Archive')}-cover.jpg"
    state["cover"].write_bytes(_png(92, 43))
    return state


def _fetch():
    return artwork.fetch(GAME, "Blue Archive", "cover")


def test_a_wide_cover_is_replaced_by_the_upright_one(cache):
    found = _fetch()
    assert imagecodec.size(found) == (60, 90)
    assert [p.name for p in cache["cover"].parent.iterdir()] == [found.name]
    assert _fetch() == found and cache["asked"] == 1


def test_an_upright_cover_asks_nothing(cache):
    cache["cover"].write_bytes(_png(60, 90))
    assert _fetch() == cache["cover"] and cache["asked"] == 0


@pytest.mark.parametrize("change", [{"assets": {}}, {"body": None}, {"body": _png(90, 60)}])
def test_the_wide_cover_stays_when_steam_has_no_better_one(cache, change):
    cache.update(change)
    assert _fetch() == cache["cover"]
    assert [p.name for p in cache["cover"].parent.iterdir()] == [cache["cover"].name]
    assert _fetch() == cache["cover"] and cache["asked"] == 1


def test_a_cover_that_was_just_recoded_is_found_again(cache):
    recoded = cache["cover"].with_suffix(".webp")
    cache["cover"].rename(recoded)
    cache["assets"] = {}
    assert artwork._upright_steam_cover(GAME, "blue-archive", cache["cover"]) == recoded
