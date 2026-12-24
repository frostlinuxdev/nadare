# SPDX-License-Identifier: GPL-3.0-or-later
"""osu! has a logo and no key art: its cover is that logo, whole, on an upright card."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtGui")

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice  # noqa: E402
from PyQt6.QtGui import QColor, QImage  # noqa: E402

from nadare.core import artindex, artwork, imagecodec  # noqa: E402
from nadare.qtbridge.images import QtImageCodec  # noqa: E402

OSU = {"backend": "native-osu", "title": "osu!"}
OLD = "https://assets.ppy.sh/logo-with-background.png"
LOGO = artwork._PUBLISHER_FIXED["native-osu"][0]


def _logo() -> bytes:
    """A white square, with a clear border around it, as a see-through PNG."""
    image = QImage(100, 100, QImage.Format.Format_ARGB32)
    image.fill(QColor(0, 0, 0, 0))
    for x in range(10, 90):
        for y in range(10, 90):
            image.setPixelColor(x, y, QColor(255, 255, 255))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


@pytest.fixture
def cache(monkeypatch, tmp_path, qapp):
    covers = tmp_path / "covers"
    covers.mkdir()
    monkeypatch.setattr(imagecodec, "_codec", QtImageCodec())
    monkeypatch.setattr(artwork, "cache_dir", lambda: covers)
    monkeypatch.setattr(artwork, "_index_art", lambda *a, **k: None)
    monkeypatch.setattr(artwork, "_index_failures", {})
    artindex.reset()
    state = {"dir": covers, "asked": [], "offline": False}

    def download(url, **_kwargs):
        state["asked"].append(url)
        if state["offline"]:
            raise OSError("offline")
        return _logo(), "png"

    monkeypatch.setattr(artwork, "_download", download)
    return state


def _old_cover(cache, source=OLD):
    old = cache["dir"] / "osu-cover.png"
    old.write_bytes(_logo())
    if source:
        artwork.src_sidecar(old).write_text(source, encoding="utf-8")
    return old


def test_the_cover_is_upright_and_holds_the_whole_logo(cache):
    path = artwork.fetch(OSU, "osu!", "cover")
    image = QImage(str(path))
    assert image.height() * 2 == image.width() * 3
    assert not image.hasAlphaChannel() or image.pixelColor(0, 0).alpha() == 255
    middle = image.height() // 2
    white = [x for x in range(image.width()) if image.pixelColor(x, middle).green() > 240]
    assert white[0] > image.width() * 0.1 and white[-1] < image.width() * 0.9
    top, bottom = image.pixelColor(5, 5), image.pixelColor(5, image.height() - 6)
    assert top.red() > top.green() and top.lightness() > bottom.lightness()
    assert artwork.src_sidecar(path).read_text(encoding="utf-8") == LOGO


def test_the_square_cover_of_older_versions_is_replaced_once(cache):
    old = _old_cover(cache)
    path = artwork.fetch(OSU, "osu!", "cover")
    assert imagecodec.size(path)[0] < imagecodec.size(path)[1]
    assert path == old or not old.exists()
    assert artwork.fetch(OSU, "osu!", "cover") == path
    assert cache["asked"] == [LOGO]


def test_offline_keeps_the_old_cover_and_does_not_ask_every_time(cache):
    old = _old_cover(cache)
    cache["offline"] = True
    assert artwork.fetch(OSU, "osu!", "cover") == old
    assert artwork.fetch(OSU, "osu!", "cover") == old
    assert old.is_file() and cache["asked"] == [LOGO]


def test_a_cover_from_elsewhere_stays(cache):
    old = _old_cover(cache, source=None)
    assert artwork.fetch(OSU, "osu!", "cover") == old
    assert cache["asked"] == []


def test_without_a_codec_no_bare_logo_is_stored(cache, monkeypatch):
    monkeypatch.setattr(imagecodec, "_codec", None)
    monkeypatch.setattr(artwork, "_optional_candidates", lambda *a: iter(()))
    assert artwork.fetch(OSU, "osu!", "cover") is None
    assert not list(cache["dir"].iterdir())
