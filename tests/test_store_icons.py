# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A game's own square icon, not a crop of its key art, in the rail and on shortcuts."""

from __future__ import annotations

import os
import time
from urllib.parse import parse_qs, urlparse

import pytest
from PyQt6.QtGui import QColor, QImage

from nadare.core import artwork, gameicons, storeicons

HSR = storeicons.APPS["direct-hsr"]
ICON_URL = "https://is1-ssl.mzstatic.com/image/thumb/a/hsr/512x512bb.jpg"


def _image(path, colour, size=(64, 64)):
    image = QImage(*size, QImage.Format.Format_RGB32)
    image.fill(QColor(colour))
    path.parent.mkdir(parents=True, exist_ok=True)
    assert image.save(str(path))
    return path


@pytest.fixture
def shop(monkeypatch):
    """A fake App Store: what was asked, and what was downloaded."""
    calls = {"lookups": [], "downloads": [], "url": ICON_URL}

    def get(url, **_kwargs):
        calls["lookups"].append(url)
        return {"results": [{"trackId": HSR.app_id, "artworkUrl512": calls["url"]}]}

    def download(url, slug, kind, hosts=(), **_kwargs):
        calls["downloads"].append((url, slug, kind, hosts))
        return _image(artwork.cache_dir() / f"{slug}-{kind}.jpg", "red")

    monkeypatch.setattr(storeicons, "http_get_json", get)
    monkeypatch.setattr(artwork, "download", download)
    return calls


def test_an_icon_is_fetched_once_and_then_read_from_disk(shop):
    profile = {"backend": "direct-hsr", "title": "Honkai: Star Rail"}
    assert storeicons.cached(profile) is None
    assert storeicons.refresh([profile]) is True
    assert storeicons.cached(profile).name == "direct-hsr-icon.jpg"
    assert storeicons.refresh([profile]) is False
    assert len(shop["lookups"]) == 1
    assert shop["downloads"] == [(ICON_URL, "direct-hsr", "icon", storeicons.ICON_HOSTS)]


def test_the_lookup_does_not_say_which_games_are_in_the_library(shop):
    storeicons.refresh([{"backend": "direct-hsr"}])
    asked = parse_qs(urlparse(shop["lookups"][0]).query)
    everyone = {str(app.app_id) for app in storeicons.APPS.values() if app.country == HSR.country}
    assert set(asked["id"][0].split(",")) == everyone


def test_an_old_icon_is_looked_up_again(shop):
    profile = {"backend": "direct-hsr"}
    storeicons.refresh([profile])
    old = time.time() - storeicons.MAX_AGE - 60
    os.utime(storeicons.cached(profile), (old, old))
    storeicons.refresh([profile])
    assert len(shop["lookups"]) == 2
    storeicons.refresh([profile])  # the check counts, also when the picture is the same
    assert len(shop["lookups"]) == 2


def test_an_icon_on_another_host_is_refused(shop):
    shop["url"] = "https://example.com/icon.jpg"
    assert storeicons.refresh([{"backend": "direct-hsr"}]) is False
    assert shop["downloads"] == []


def test_offline_keeps_what_is_there(monkeypatch):
    def offline(url, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(storeicons, "http_get_json", offline)
    profile = {"backend": "direct-hsr"}
    path = _image(artwork.cache_dir() / "direct-hsr-icon.jpg", "red")
    os.utime(path, (1, 1))
    assert storeicons.refresh([profile, {"backend": "wine"}, {}]) is False
    assert storeicons.cached(profile) == path


def test_a_steam_game_is_known_by_its_app_id():
    assert storeicons.key({"backend": "steam", "steam_app_id": 3224770}) == "steam-3224770"
    assert storeicons.key({"backend": "steam", "steam_app_id": 1}) is None
    assert storeicons.key({"backend": "wine"}) is None


def test_the_rail_never_crops_key_art_into_an_icon(qapp, tmp_path):
    from nadare.gui.icon_tiles import icon_candidates

    cover = _image(tmp_path / "cover.png", "blue", (200, 300))
    profile = {"backend": "direct-hsr", "cover": str(cover), "hero": str(cover)}
    assert icon_candidates(profile) == []
    icon = _image(artwork.cache_dir() / "direct-hsr-icon.jpg", "red")
    assert icon_candidates(profile) == [str(icon)]


def test_a_chosen_icon_comes_before_the_store_icon(qapp, tmp_path):
    from nadare.gui.icon_tiles import icon_candidates

    store = _image(artwork.cache_dir() / "direct-hsr-icon.jpg", "red")
    mine = _image(tmp_path / "mine.png", "green")
    logo = _image(tmp_path / "logo.png", "blue")
    assert icon_candidates({"backend": "direct-hsr", "icon": str(mine), "logo": str(logo)}) == [
        str(mine), str(store), str(logo)
    ]


def test_the_rail_shows_an_icon_that_arrives_later(qapp):
    from nadare.gui.sidebar import SidebarGames

    rail = SidebarGames()
    rail.set_profiles({"hsr": {"backend": "direct-hsr", "title": "Honkai: Star Rail"}})
    _image(artwork.cache_dir() / "direct-hsr-icon.jpg", "red")
    rail.reload_icons()
    rail._images.wait()
    colour = rail.row("hsr").icon.pixmap().toImage().pixelColor(24, 24)
    assert colour.red() > 240 and colour.blue() < 15


def test_a_shortcut_uses_the_icon_before_the_cover(tmp_path):
    cover = _image(tmp_path / "cover.png", "blue", (200, 300))
    profile = {"backend": "direct-hsr", "cover": str(cover)}
    assert gameicons.source_image(profile) == cover
    icon = _image(artwork.cache_dir() / "direct-hsr-icon.jpg", "red")
    assert gameicons.source_image(profile) == icon
