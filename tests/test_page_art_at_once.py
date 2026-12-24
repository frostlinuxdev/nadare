# SPDX-License-Identifier: GPL-3.0-or-later
"""A game page shows the picture that is already on disk at once, and keeps it steady.

The page used to wait for the art lookup, which asks the publisher first, and it was emptied and
filled again when the open game was clicked in the sidebar. A news picture was also saved over
the publisher's background, a small image stretched over the whole page.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from types import SimpleNamespace

from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from nadare.core import artwork, news
from nadare.core.config import Config
from nadare.gui.main_window import MainWindow
from nadare.gui.workers import BackendWorker

WUWA = {"backend": "direct-wuwa", "title": "Wuthering Waves"}
ARK = {"backend": "arknights-yostar", "title": "Arknights"}


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def picture(kind, profile, width=1280, height=720, colour=0x336699):
    root = artwork.cache_dir()
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{artwork.slug(profile, profile['title'])}-{kind}.png"
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(colour)
    assert image.save(str(path))
    return path


@pytest.fixture
def window(tmp_path, qapp):
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.add_profile("wuwa", **WUWA)
    config.add_profile("ark", **ARK)
    win = MainWindow(config)
    win.controller.start = lambda profile, op, payload=None: True
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


def test_the_picture_on_disk_shows_before_any_lookup(window):
    picture("cover-wide", WUWA)
    window.open_game("wuwa")
    window.game.wait_for_images()
    assert window.game.hero.has_art()


def test_a_game_without_a_picture_does_not_keep_the_last_ones(window):
    picture("cover-wide", WUWA)
    window.open_game("wuwa")
    window.game.wait_for_images()
    window.open_game("ark")
    window.game.wait_for_images()
    assert not window.game.hero.has_art()


def test_the_page_is_never_empty_between_two_games_with_pictures(window):
    picture("cover-wide", WUWA)
    picture("cover-wide", ARK, colour=0x993333)
    window.open_game("wuwa")
    window.game.wait_for_images()
    seen = []
    window.game.hero.source_changed.connect(lambda: seen.append(window.game.hero.has_art()))
    window.open_game("ark")
    window.game.wait_for_images()
    assert seen and all(seen)


def test_clicking_the_open_game_again_changes_nothing(window):
    picture("cover-wide", WUWA)
    window.sidebar_games.open_game.emit("wuwa")
    window.game.wait_for_images()
    changes = []
    window.game.hero.source_changed.connect(lambda: changes.append(1))
    seq = window.game._profile_seq
    window.sidebar_games.open_game.emit("wuwa")
    window.game.wait_for_images()
    assert changes == []
    assert window.game._profile_seq == seq


def test_the_sidebar_still_leads_back_from_another_page(window):
    window.sidebar_games.open_game.emit("wuwa")
    window.show_library()
    window.sidebar_games.open_game.emit("wuwa")
    assert window.stack.currentWidget() is not window.library


def test_the_players_own_background_comes_first(qapp, tmp_path):
    picture("cover-wide", WUWA)
    own = tmp_path / "own.png"
    image = QImage(160, 90, QImage.Format.Format_RGB32)
    assert image.save(str(own))
    assert artwork.page_art({**WUWA, "custom_background": str(own)}) == own


def test_the_publishers_background_beats_the_listed_one(qapp):
    picture("cover-wide", ARK)
    official = picture("official-hero", ARK)
    assert artwork.page_art(ARK) == official


def test_a_small_picture_is_not_stretched_over_the_page(qapp):
    """An earlier version saved a news thumbnail in the background's place."""
    wide = picture("cover-wide", ARK)
    picture("official-hero", ARK, 305, 171)
    assert artwork.page_art(ARK) == wide


def test_a_kind_without_art_has_none(qapp):
    profile = {"backend": "wine", "title": "Tool"}
    picture("cover-wide", profile)
    assert artwork.page_art(profile) is None


@pytest.mark.parametrize(("profile", "wanted"), [(ARK, False), (WUWA, True)])
def test_news_leaves_the_background_to_a_publisher_feed(
    qapp, tmp_path, monkeypatch, profile, wanted
):
    asked = {}

    def load(source, **kwargs):
        asked.update(kwargs)
        return news.NewsResult(items=[], available=True)

    monkeypatch.setattr(news, "load", load)

    class Backend:
        kind = profile["backend"]
        news_source = staticmethod(lambda: None)

        def __init__(self):
            self.ctx = SimpleNamespace(profile=profile)

    config = Config.load(tmp_path / "config.json")
    BackendWorker(config, "g", "news")._load_news(Backend())
    assert asked["with_hero"] is wanted


def test_news_without_a_hero_downloads_only_thumbnails(monkeypatch):
    kinds = []
    monkeypatch.setattr(
        artwork, "download", lambda url, slug, kind, hosts, **k: kinds.append(kind) or f"/t/{kind}"
    )
    item = {
        "id": "1", "title": "t", "url": "https://cdn.example/1", "category": "",
        "published_ms": 1, "image": "https://cdn.example/1.png",
    }
    result = news.load(
        lambda: news.NewsResult(items=[item]),
        key="nohero", hosts=("cdn.example",), ttl=0, with_hero=False,
    )
    assert result.hero is None
    assert kinds == ["thumb"]
