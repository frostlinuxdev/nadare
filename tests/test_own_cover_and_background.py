# SPDX-License-Identifier: GPL-3.0-or-later
"""A game's own cover and its own background are two choices.

The background belongs to the game's page and the wide cards, the cover to the poster. The
background used to reach the Library's cards only, never the page it is named after.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from types import SimpleNamespace

from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from nadare.core import artwork, yostar
from nadare.core.config import Config
from nadare.gui import main_window as mw
from nadare.gui.library import poster_candidates
from nadare.gui.main_window import MainWindow
from nadare.gui.settings import SettingsPage
from nadare.gui.workers import BackendWorker


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def picture(path, width, height):
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(0x336699)
    assert image.save(str(path))
    return path


def media(tmp_path, profile):
    config = Config.load(tmp_path / "config.json")
    backend = SimpleNamespace(ctx=SimpleNamespace(profile=profile))
    return BackendWorker(config, "g", "media")._load_media(backend)


def test_the_game_page_shows_the_chosen_background(qapp, tmp_path, monkeypatch):
    own = picture(tmp_path / "own.png", 160, 90)
    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: pytest.fail("looked for other art"))
    found = media(tmp_path, {"backend": "direct-wuwa", "title": "W", "custom_background": str(own)})
    assert found["hero"] == str(own)


def test_it_beats_the_publishers_picture_and_keeps_the_banners(qapp, tmp_path, monkeypatch):
    own = picture(tmp_path / "own.png", 160, 90)
    monkeypatch.setattr(yostar, "configured_media", lambda profile: "https://example.invalid/m")
    monkeypatch.setattr(yostar, "load_media", lambda source, **k: {})
    monkeypatch.setattr(
        yostar, "cache_media", lambda *a, **k: {"hero": "/theirs.png", "banners": [{"a": 1}]}
    )
    found = media(
        tmp_path, {"backend": "arknights-yostar", "title": "A", "custom_background": str(own)}
    )
    assert (found["hero"], found["banners"]) == (str(own), [{"a": 1}])


def test_a_chosen_background_that_is_gone_falls_back(qapp, tmp_path, monkeypatch):
    other = picture(tmp_path / "other.png", 160, 90)
    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: other)
    found = media(
        tmp_path,
        {"backend": "direct-wuwa", "title": "W", "custom_background": str(tmp_path / "gone.png")},
    )
    assert found["hero"] == str(other)


@pytest.fixture
def page(qapp, tmp_path):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("w", backend="wine", title="W")
    config.save()
    settings = SettingsPage()
    settings.load(config, "w")
    yield config, settings
    settings.deleteLater()


def test_cover_and_background_are_saved_apart(page, tmp_path):
    config, settings = page
    cover = picture(tmp_path / "cover.png", 60, 90)
    background = picture(tmp_path / "wide.png", 160, 90)
    settings.cover.setText(str(cover))
    settings.background.setText(str(background))
    settings.save()
    saved = Config.load(config.path).profiles["w"]
    assert saved["cover"] != saved["custom_background"]
    assert artwork.art_source(saved)["cover"] == artwork.SOURCE_USER
    assert poster_candidates(saved)[0] == saved["cover"]
    settings.load(config, "w")
    assert settings.cover.text() == saved["cover"]
    assert settings.background.text() == saved["custom_background"]


def test_clearing_the_cover_gives_the_games_own_back(page, tmp_path):
    config, settings = page
    settings.cover.setText(str(picture(tmp_path / "cover.png", 60, 90)))
    settings.save()
    settings.load(config, "w")
    settings.cover.clear()
    settings.save()
    saved = Config.load(config.path).profiles["w"]
    assert not saved.get("cover")
    assert "cover" not in artwork.art_source(saved)


def test_a_cover_nadare_found_is_not_shown_as_chosen_and_survives_a_save(page, tmp_path):
    config, settings = page
    found = picture(tmp_path / "found.png", 60, 90)
    config.profiles["w"]["cover"] = str(found)
    config.save()
    settings.load(config, "w")
    assert settings.cover.text() == ""
    settings.title.setText("New name")
    settings.save()
    saved = Config.load(config.path).profiles["w"]
    assert saved["cover"] == str(found)
    assert artwork.art_source(saved).get("cover") != artwork.SOURCE_USER


@pytest.mark.parametrize("kind", ["direct-wuwa", "wine"])
def test_saving_the_settings_renews_the_page(qapp, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(mw.BackendController, "start", lambda *a, **k: False)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("g", backend=kind, title="G")
    window = MainWindow(config, profile="g")
    started = []
    try:
        monkeypatch.setattr(
            window, "_start", lambda name, op, *a, **k: started.append((name, op)) or True
        )
        window.open_game("g")
        snap = window._snapshots.setdefault("g", {})
        snap["media"] = {"hero": "/old.png", "banners": []}
        snap["media_at"] = snap["news_at"] = mw.time.monotonic()
        config.profiles["g"]["custom_background"] = str(picture(tmp_path / "o.png", 160, 90))
        window._settings_return = "g"
        window._on_settings_saved("g")
        window._after_status("g")
        assert ("g", "media") in started
        assert "media" not in window._snapshots["g"]
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
