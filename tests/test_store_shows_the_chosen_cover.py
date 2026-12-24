# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Store shows the cover the art index chose, also a wide one, like the Library does."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtGui import QColor, QImage

from nadare.core import artindex, artwork
from nadare.gui import store

KIND = "arknights-yostar"
CHOSEN = "https://launcher-pkg-ark-en.yo-star.com/chosen.jpg"
OTHER = "https://webusstatic.yo-star.com/other.jpg"


@pytest.fixture(autouse=True)
def index():
    def entry(url):
        return {"url": url, "orientation": "wide", "width": 1280, "height": 734}

    artindex.reset()
    artindex.set_loader(
        lambda: {
            "schema": 1,
            "updated": "2026-12-23",
            "games": {KIND: {"cover": [entry(CHOSEN), entry(OTHER)], "wide": [entry(OTHER)]}},
        }
    )
    artindex.lookup(KIND, wait=True)
    yield
    artindex.reset()


def _picture(folder, name, source, size=(128, 73)):
    image = QImage(*size, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    path = folder / name
    assert image.save(str(path))
    artwork.src_sidecar(path).write_text(source, encoding="utf-8")
    return path


def _shown(monkeypatch, cover, wide):
    shown = []

    class Signals:
        class finished:  # noqa: N801 - the signal's own name
            @staticmethod
            def emit(_kind, path):
                shown.append(path)

    monkeypatch.setattr(
        artwork, "fetch", lambda *a, **k: wide if k.get("art") == "wide" else cover
    )
    store._FetchArt(KIND, "Arknights", Signals).run()
    return shown


def test_a_wide_cover_chosen_by_the_index_is_kept(monkeypatch, tmp_path):
    cover = _picture(tmp_path, "cover.png", CHOSEN)
    wide = _picture(tmp_path, "wide.png", OTHER)
    assert _shown(monkeypatch, cover, wide) == [cover]


def test_a_wide_cover_from_elsewhere_still_gives_way(monkeypatch, tmp_path):
    cover = _picture(tmp_path, "cover.png", "https://example.invalid/news.jpg")
    wide = _picture(tmp_path, "wide.png", OTHER)
    assert _shown(monkeypatch, cover, wide) == [wide]


def test_a_cover_without_a_recorded_source_gives_way(monkeypatch, tmp_path):
    cover = _picture(tmp_path, "cover.png", CHOSEN)
    artwork.src_sidecar(cover).unlink()
    wide = _picture(tmp_path, "wide.png", OTHER)
    assert _shown(monkeypatch, cover, wide) == [wide]
