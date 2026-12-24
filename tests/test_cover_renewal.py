# SPDX-License-Identifier: GPL-3.0-or-later
"""A newer cover in the project's list reaches the Library at the next start."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtGui")

from PyQt6.QtCore import QCoreApplication, QElapsedTimer, QThread  # noqa: E402
from PyQt6.QtGui import QColor, QImage  # noqa: E402

from nadare.core import artindex, artwork, imagecodec  # noqa: E402
from nadare.core.config import Config  # noqa: E402
from nadare.gui.main_window import MainWindow  # noqa: E402
from nadare.qtbridge.images import QtImageCodec  # noqa: E402

HOST = "https://cdn2.unrealengine.com/"
OLD, NEW = HOST + "old.png", HOST + "new.png"
HSR = {"backend": "direct-hsr", "title": "Honkai: Star Rail"}


def _png(tmp_path, colour: str) -> bytes:
    image = QImage(200, 300, QImage.Format.Format_RGB32)
    image.fill(QColor(colour))
    path = tmp_path / f"{colour}.png"
    image.save(str(path))
    return path.read_bytes()


def _entry(url: str) -> dict:
    return {"url": url, "orientation": "portrait", "width": 200, "height": 300}


@pytest.fixture
def covers(monkeypatch, tmp_path, qapp):
    folder = tmp_path / "covers"
    folder.mkdir()
    pictures = {OLD: _png(tmp_path, "red"), NEW: _png(tmp_path, "blue")}
    state = {"list": [OLD], "asked": [], "offline": False}

    def document():
        entry = [_entry(url) for url in state["list"]]
        return {"schema": 1, "games": {"direct-hsr": {"cover": entry}}}

    def download(url, **_kwargs):
        state["asked"].append(url)
        if state["offline"]:
            raise OSError("offline")
        return pictures[url], "png"

    monkeypatch.setattr(imagecodec, "_codec", QtImageCodec())
    monkeypatch.setattr(artwork, "cache_dir", lambda: folder)
    monkeypatch.setattr(artwork, "_download", download)
    monkeypatch.setattr(artwork, "_index_failures", {})
    artindex.reset()
    state["document"] = document
    artindex.set_loader(document)
    assert artwork.fetch(HSR, HSR["title"], "cover", wait_for_index=True)
    state["asked"].clear()
    yield state
    artindex.set_loader(None)
    artindex.reset()


def _publish(covers, *urls):
    covers["list"] = list(urls)
    artindex.reset()
    artindex.set_loader(covers["document"])


def _source():
    cover = artwork.cached(artwork.slug(HSR, HSR["title"]), "cover")
    return artwork.src_sidecar(cover).read_text(encoding="utf-8")


def test_a_newer_cover_replaces_the_one_on_disk(covers):
    _publish(covers, NEW, OLD)
    assert artwork.renew_covers([HSR]) is True
    assert _source() == NEW
    assert artwork.renew_covers([HSR]) is False
    assert covers["asked"] == [NEW], "an unchanged cover is not fetched again"


def test_offline_keeps_the_old_cover(covers):
    _publish(covers, NEW)
    covers["offline"] = True
    assert artwork.renew_covers([HSR]) is False
    assert _source() == OLD


def test_a_cover_the_player_chose_is_left_alone(covers, tmp_path):
    _publish(covers, NEW)
    mine = {**HSR, "cover": str(tmp_path / "blue.png")}
    artwork.set_art_source(mine, "cover", artwork.SOURCE_USER)
    assert artwork.renew_covers([mine]) is False
    assert covers["asked"] == []


def test_a_game_the_list_does_not_know_is_not_looked_up(covers, monkeypatch):
    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: pytest.fail("looked up"))
    assert artwork.renew_covers([{"backend": "wine", "title": "Mine"}, {}]) is False


def test_osu_takes_its_new_logo_picture(covers, tmp_path, monkeypatch):
    game = {"backend": "native-osu", "title": "osu!"}
    logo = artwork._PUBLISHER_FIXED["native-osu"][0]
    picture = _png(tmp_path, "blue")
    monkeypatch.setattr(artwork, "_download", lambda url, **_k: (picture, "png"))
    old = artwork.cache_dir() / f"{artwork.slug(game, game['title'])}-cover.png"
    old.write_bytes(_png(tmp_path, "red"))
    artwork.src_sidecar(old).write_text(artwork._FIXED_REPLACES["native-osu"], encoding="utf-8")
    assert artwork.renew_covers([game]) is True
    cover = artwork.cached(artwork.slug(game, game["title"]), "cover")
    assert artwork.src_sidecar(cover).read_text(encoding="utf-8") == logo


def test_closing_stops_between_games(covers):
    _publish(covers, NEW)
    assert artwork.renew_covers([HSR], stopped=lambda: True) is False
    assert covers["asked"] == []


def _shows(win, colour: str) -> bool:
    """Wait until the card draws the red or the blue picture (its size settles first)."""
    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < 5000:
        QCoreApplication.processEvents()
        win.library.wait_for_images()
        image = win.library._card_widgets["hsr"].art.grab().toImage()
        pixel = image.pixelColor(image.width() // 2, image.height() // 3)
        red, blue = pixel.red(), pixel.blue()
        if (red > 2 * blue) if colour == "red" else (blue > 2 * red):
            return True
        QThread.msleep(10)
    return False


def test_the_open_library_shows_the_newer_cover(covers, tmp_path, qapp):
    config = Config.load(tmp_path / "config.json")
    config.data["profiles"] = {"hsr": dict(HSR)}
    win = MainWindow(config)
    try:
        win.resize(1280, 800)
        win.show()
        win.show_library()
        assert _shows(win, "red")
        card = win.library._card_widgets["hsr"]
        _publish(covers, NEW)
        win._renew_covers()
        assert _shows(win, "blue")
        assert win.library._card_widgets["hsr"] is card, "the cards are not rebuilt"
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_an_open_store_asks_again_and_a_closed_one_does_not(qapp, monkeypatch):
    from nadare.gui.store_flow import StoreFlow

    flow = StoreFlow()
    page = flow.grid
    asked = []
    monkeypatch.setattr(page, "_request_visible_art", lambda: asked.append(True))
    page._art_requested.clear()
    page.renew_art()
    assert asked == []
    page._art_requested.add("direct-hsr")
    page.renew_art()
    assert asked == [True] and not page._art_requested
    flow.deleteLater()
