# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Opening the store again asks once more for what "Coming soon" could not load before."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QThreadPool
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication

from nadare.core import artwork, upcoming
from nadare.gui.store import StorePage

ART = "https://cdn2.unrealengine.com/a.png"
SOON = upcoming.Upcoming("Future", "Studio", "2027", art=ART)


def _settle(widget) -> None:
    for _ in range(3):
        assert QThreadPool.globalInstance().waitForDone(5000)
        QApplication.instance().processEvents()
    widget.wait_for_images()
    QApplication.instance().processEvents()


def _reopen(widget) -> None:
    widget.hide()
    widget.show()
    _settle(widget)


@pytest.fixture
def net(monkeypatch, tmp_path, qapp):
    picture = tmp_path / "a.png"
    image = QPixmap(400, 220)
    image.fill(QColor("#446677"))
    assert image.save(str(picture))
    state = {"items": [SOON], "art": picture, "downloads": 0}

    def load():
        if isinstance(state["items"], Exception):
            raise state["items"]
        return list(state["items"])

    def download(url, slug, kind, allowed_hosts):
        state["downloads"] += 1
        if isinstance(state["art"], Exception):
            raise state["art"]
        return state["art"]

    monkeypatch.setattr(upcoming, "load", load)
    monkeypatch.setattr(artwork, "fetch", lambda *a, **k: None)
    monkeypatch.setattr(artwork, "download", download)
    return state


@pytest.fixture
def store(net):
    widgets = []

    def build() -> StorePage:
        widget = StorePage()
        widgets.append(widget)
        widget.resize(1200, 800)
        widget.show()
        _settle(widget)
        return widget

    yield build
    for widget in widgets:
        widget.close()
        widget.deleteLater()
    QApplication.instance().processEvents()


@pytest.mark.parametrize("before", [[], OSError("offline")])
def test_the_row_comes_once_the_network_is_back(net, store, before):
    net["items"] = before
    widget = store()
    assert widget.upcoming_row.isHidden()
    net["items"] = [SOON]
    _reopen(widget)
    assert [card.item for card in widget._upcoming_cards] == [SOON]
    assert not widget.upcoming_row.isHidden()


@pytest.mark.parametrize("before", [None, OSError("offline")])
def test_a_missing_picture_is_asked_for_again_on_the_next_visit_only(net, store, before):
    picture, net["art"] = net["art"], before
    widget = store()
    assert net["downloads"] == 1
    widget.search.setText("f")
    widget.search.setText("")
    _settle(widget)
    assert net["downloads"] == 1  # not once per typed letter
    net["art"] = picture
    _reopen(widget)
    assert net["downloads"] == 2
    assert widget._upcoming_cards[0]._art_source is not None


def test_an_unchanged_row_is_left_alone(net, store):
    widget = store()
    card = widget._upcoming_cards[0]
    _reopen(widget)
    assert widget._upcoming_cards[0] is card
    assert net["downloads"] == 1


def test_a_failed_reload_keeps_the_row(net, store):
    widget = store()
    net["items"] = OSError("offline")
    _reopen(widget)
    assert [card.item for card in widget._upcoming_cards] == [SOON]
