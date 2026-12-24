# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The game page paints its parts once, in place, and keeps a running game's clock."""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtCore import QEvent, QObject, QPoint
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import artwork, externalpatch
from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.core.events import Event
from nadare.core.news import NewsResult
from nadare.gui.game_view import GameSnapshot, GameView
from nadare.gui.main_window import MainWindow
from nadare.gui.operation_presentation import OperationPresentation
from nadare.gui.theme import apply_theme


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def no_real_art(monkeypatch):
    monkeypatch.setattr(artwork, "fetch", lambda *args, **kwargs: None)


@pytest.fixture
def themed(qapp):
    before = qapp.styleSheet()
    apply_theme(qapp)
    yield qapp
    if before:
        qapp.setStyleSheet(before)


def _news(tag: str) -> NewsResult:
    return NewsResult(items=[
        {
            "id": f"{tag}{i}",
            "title": f"{tag}: a long article title that needs a second line in a small tile {i}",
            "category": "News",
            "published_at": 1_700_000_000_000,
            "url": f"https://example.invalid/{i}",
        }
        for i in range(8)
    ])


class _Painted(QObject):
    """Where the news stood at each paint."""

    def __init__(self, view: GameView) -> None:
        super().__init__()
        self.view, self.places = view, []

    def eventFilter(self, _object, event) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.Paint:
            view = self.view
            parts = [w for w in (*view.news_rows, *view.news_strip.tiles) if w.isVisible()]
            place = [(w.mapTo(view, QPoint(0, 0)).y(), w.height()) for w in parts]
            if place and place not in self.places:
                self.places.append(place)
        return False


@pytest.mark.parametrize("size", [(1280, 800), (1733, 1000)])
def test_news_is_painted_only_in_its_final_place(themed, size):
    view = GameView()
    profile = {"backend": "stove-czn", "title": "Sample"}
    painted = _Painted(view)
    try:
        view.resize(*size)
        view.set_profile("a", profile)
        view.show()
        for _ in range(5):
            themed.processEvents()
        themed.installEventFilter(painted)
        for show in (
            lambda: view.set_news(_news("first")),
            lambda: view.set_profile("b", profile, GameSnapshot(news=_news("second"))),
        ):
            painted.places.clear()
            show()
            view.update()
            for _ in range(20):
                themed.processEvents()
            assert len(painted.places) == 1, painted.places
    finally:
        themed.removeEventFilter(painted)
        view.close()
        view.deleteLater()


def test_the_language_button_has_room_for_its_text(themed):
    view = GameView()
    try:
        view.resize(1280, 800)
        view.set_profile("azur", {"backend": "azurpromilia-jp-yostar"})
        view._apply_status(Status("installed"))
        view.set_external((externalpatch.CPDD_EN,), "partial")
        view.show()
        for _ in range(5):
            themed.processEvents()
        button = view.external_btn
        assert button.isVisible()
        from PyQt6.QtWidgets import QStyle, QStyleOptionButton

        option = QStyleOptionButton()
        button.initStyleOption(option)
        inside = button.style().subElementRect(
            QStyle.SubElement.SE_PushButtonContents, option, button
        )
        assert inside.height() >= button.fontMetrics().height()
    finally:
        view.close()
        view.deleteLater()


def test_a_run_keeps_its_start_and_its_steps_their_times(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    runs = OperationPresentation()
    runs.busy_changed("a", "launch", True)
    now[0] = 107.0
    runs.event("a", Event("step", "starting"))
    now[0] = 500.0
    view = runs.view("a")
    assert view.started_at == 100.0
    assert view.events[0].at == 107.0
    runs.busy_changed("a", "launch", False)
    assert runs.view("a").started_at is None


def test_the_clock_goes_on_after_looking_at_another_game(qapp, tmp_path):
    config = Config.load(tmp_path / "config.json")
    for name in ("alpha", "beta"):
        config.add_profile(name, backend="arknights-yostar", title=name.title())
    window = MainWindow(config)
    window.controller.start = lambda *args, **kwargs: True
    try:
        window.open_game("alpha")
        for name in ("alpha", "beta"):
            window._on_busy(name, "launch", True)
            window._on_event(name, Event("step", "launching"))
        # Both have been running for a while.
        for name, minutes in (("alpha", 10), ("beta", 20)):
            window._operations._started[name] -= minutes * 60
            events = window._operations._events[name]
            events[0] = type(events[0])(**{**vars(events[0]), "at": events[0].at - minutes * 60})
        for name, minutes in (("beta", 20), ("alpha", 10)):
            window.open_game(name)
            window.game._tick()
            assert window.game.elapsed_label.text().startswith(f"{minutes}:0")
            # What a later crash message goes by: the game did not close right away.
            assert time.monotonic() - window.game._last_step_at >= minutes * 60
    finally:
        window.close()
        window.deleteLater()


def test_the_main_button_says_play(qapp):
    view = GameView()
    try:
        view.set_profile("sample", {"backend": "stove-czn"})
        view._apply_status(Status("installed"))
        assert view.primary.display_text() == "Play"
        assert view.primary.glyph() == "play"
    finally:
        view.close()
        view.deleteLater()
