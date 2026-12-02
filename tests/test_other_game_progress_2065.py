# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2065: another game's update must never show on the open game's page.

A tester saw DNA's update progress while the Azur Promilia page was open (b29-rc6).
This starts a long fake update for DNA, lets it keep sending step/progress/log/status
events, then opens Azur by every path the window offers. Every widget of the page must
belong to Azur. The sidebar's Downloads count is global on purpose; the page is not.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QLabel, QPushButton
except Exception:  # pragma: no cover - optional GUI dependencies
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.core.events import Event
from nadare.gui.main_window import PAGE_DOWNLOADS, PAGE_LIBRARY, PAGE_SETTINGS, MainWindow
from nadare.gui.workers import BackendController

DNA = "dna"
AZUR = "azur"

#: Text that only DNA's update puts on screen. "Update" alone is not here: Azur's own
#: page may offer its own Update button. The busy-only words are added to DNA_MARKERS.
DNA_EVENT_MARKERS = (
    "Duet Night Abyss",
    "Downloading update",
    "1.2 GiB",
    "3ca5.uab",
    "9f1e.uab",
    "9.9 GiB",
    "Verifying downloaded files",
    "12 of 400",
)
DNA_MARKERS = DNA_EVENT_MARKERS + ("UPDATING", "CANCEL")


class FakeWorker:
    """The controller's existing fake: a job that stays running until the test ends it."""

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.payload = None

    def isRunning(self) -> bool:  # noqa: N802 - Qt naming
        return True

    def cancel(self) -> None:
        pass

    def setParent(self, _parent) -> None:  # noqa: N802 - Qt naming
        pass

    def wait(self, _ms: int = 0) -> bool:
        return False


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path: Path, qapp, monkeypatch) -> MainWindow:
    """A real window with DNA updating and Azur installed, both with a known status."""

    def fake_spawn(self, profile, operation, payload=None):
        if operation in ("status", "news", "media", "check_update"):
            return True  # background probes do not need a worker here
        self._workers[profile] = FakeWorker(operation)
        self.busy.emit(profile, operation, True)
        return True

    monkeypatch.setattr(BackendController, "_spawn", fake_spawn)
    config = Config.load(tmp_path / "config.json")
    config.data["check_updates"] = False
    config.data["check_notices"] = False
    config.add_profile(DNA, backend="direct-dna", title="Duet Night Abyss")
    config.add_profile(AZUR, backend="azurpromilia-jp-yostar", title="Azur Promilia")
    win = MainWindow(config)
    win.show()
    win._on_result(DNA, "status", Status("installed"))
    win._on_result(AZUR, "status", Status("installed"))
    qapp.processEvents()
    yield win
    win.controller._workers.clear()
    win.controller._waiting.clear()
    win.controller._paused.clear()
    win.controller._pending.clear()
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _a_events() -> list[Event]:
    """What a long DNA update sends: a step, byte progress, console lines, a phase line."""
    return [
        Event("step", "Downloading update", 0.05),
        Event(
            "progress",
            "Downloading 1.2 GiB of 3.5 GiB",
            0.34,
            data={"stage": "download", "done": 1288490188, "total": 3758096384},
        ),
        Event("log", "dna-pack-3ca5.uab"),
        Event("status", "Verifying downloaded files"),
        Event("log", "checking 12 of 400 files"),
    ]


def _start_dna_update(win: MainWindow) -> None:
    """Open DNA, start its update through the real controller path, let it send events."""
    win.open_game(DNA)
    assert win._start(DNA, "update") is True
    assert win._operations.busy.get(DNA) == "update"
    for event in _a_events():
        win._on_event(DNA, event)
    assert "UPDATING" in win.game.badge.text()


def _keep_a_updating(win: MainWindow) -> None:
    """The update is long: more of its events arrive while the other page is open."""
    for event in _a_events():
        win._on_event(DNA, event)


def _visible_texts(page) -> list[str]:
    """Every text a user could read on ``page`` right now."""
    texts: list[str] = []
    for widget_type in (QLabel, QPushButton):
        for child in page.findChildren(widget_type):
            if child.isVisibleTo(page):
                texts.append(child.text())
    return texts


def _assert_azur_page_has_nothing_of_dna(win: MainWindow) -> None:
    game = win.game
    assert game.profile == AZUR
    assert game.title.text() == "Azur Promilia"
    # Progress bar, its value and visibility.
    assert game.progress.isHidden(), "another game's progress bar is on this page"
    assert game.progress.value() == 0
    # Status line, badge and busy pill.
    assert game.badge.text() == "READY", game.badge.text()
    assert "UPDATING" not in game.badge.text()
    assert game.badge.toolTip() == ""
    assert game.step_label.text() == ""
    assert game.detail_label.text() == ""
    assert game.elapsed_label.text() == ""
    # Console.
    assert game.console.toPlainText() == ""
    # Primary button and the busy-only controls around it.
    assert game.primary.text() == "LAUNCH", game.primary.text()
    assert game.primary.isEnabled()
    assert game.primary.toolTip() == ""
    assert game.pause_button.isHidden()
    assert game.cancel_paused_button.isHidden()
    assert game.queue_row.isHidden()
    # Sidebar footer.
    assert win.side_status.text() == "Viewing Azur Promilia", win.side_status.text()
    # And no visible widget of the page still says anything DNA's update said.
    visible = _visible_texts(game)
    for marker in DNA_MARKERS:
        assert all(marker not in text for text in visible), (marker, visible)


def _open_azur_from_library(win: MainWindow, qapp) -> None:
    win.show_library()
    assert win.stack.currentIndex() == PAGE_LIBRARY
    card = win.library._cards[AZUR]
    assert not card.isHidden()
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    qapp.processEvents()


def test_opening_b_from_a_library_card_shows_only_b(window, qapp):
    _start_dna_update(window)
    _open_azur_from_library(window, qapp)
    _assert_azur_page_has_nothing_of_dna(window)
    _keep_a_updating(window)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_opening_b_from_the_sidebar_shows_only_b(window, qapp):
    _start_dna_update(window)
    row = window.sidebar_games.row(AZUR)
    assert row is not None
    QTest.mouseClick(row, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)
    _keep_a_updating(window)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_coming_back_from_the_downloads_page_shows_only_b(window, qapp):
    _start_dna_update(window)
    window.show_downloads()
    assert window.stack.currentIndex() == PAGE_DOWNLOADS
    # The Downloads page lists DNA's update by design; it must not follow to Azur.
    assert window.downloads.row(DNA) is not None
    window.library_button.click()  # back to the Library, as the sidebar offers
    card = window.library._cards[AZUR]
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)
    _keep_a_updating(window)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_opening_b_from_its_downloads_row_shows_only_b(window, qapp):
    """The Downloads page row for B opens B; B may be waiting, but never shows A's work."""
    _start_dna_update(window)
    assert window._start(AZUR, "install") is True
    assert AZUR in window.controller._waiting  # the one running install is DNA's update
    window.show_downloads()
    row = window.downloads.row(AZUR)
    assert row is not None
    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
    qapp.processEvents()
    assert window.game.profile == AZUR
    # B's own queued state is on the page: waiting for the slot DNA's update holds.
    assert window.game.badge.text() == "WAITING"
    assert window.game.primary.text() == "CANCEL"
    console = window.game.console.toPlainText()
    for marker in DNA_EVENT_MARKERS:
        assert marker not in console, (marker, console)
    assert window.side_status.text() == "Viewing Azur Promilia"
    visible = _visible_texts(window.game)
    for marker in DNA_EVENT_MARKERS:
        assert all(marker not in text for text in visible), (marker, visible)
    _keep_a_updating(window)
    qapp.processEvents()
    assert window.game.badge.text() == "WAITING"
    visible = _visible_texts(window.game)
    for marker in DNA_EVENT_MARKERS:
        assert all(marker not in text for text in visible), (marker, visible)


def test_coming_back_from_settings_shows_only_b(window, qapp):
    _start_dna_update(window)
    # Reach Azur's page first, then leave it for Settings and come back the normal way.
    _open_azur_from_library(window, qapp)
    window.open_settings()
    assert window.stack.currentIndex() == PAGE_SETTINGS
    window.settings.cancelled.emit()
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)
    _keep_a_updating(window)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_opening_b_from_a_library_search_result_shows_only_b(window, qapp):
    _start_dna_update(window)
    window.show_library()
    window.library.search.setText("Azur")
    qapp.processEvents()
    card = window.library._cards[AZUR]
    assert not card.isHidden(), "the search result for Azur is not shown"
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)
    _keep_a_updating(window)
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_an_a_event_still_queued_when_b_opens_lands_on_a_only(window, qapp):
    _start_dna_update(window)
    seen: list[tuple[str, Event]] = []
    window.controller.backend_event.connect(lambda profile, event: seen.append((profile, event)))

    late = [
        Event("step", "Downloading update", 0.77),
        Event("log", "dna-pack-9f1e.uab"),
        Event("status", "Verifying downloaded files"),
        Event("progress", "Downloading 9.9 GiB", 0.77),
    ]

    def worker_emit() -> None:
        for event in late:
            window.controller.backend_event.emit(DNA, event)

    thread = threading.Thread(target=worker_emit)
    thread.start()
    thread.join()
    assert seen == [], "the events were delivered before the switch, not queued"

    _open_azur_from_library(window, qapp)
    qapp.processEvents()  # Qt delivers the queued DNA events now, with Azur open
    assert [event.message for _profile, event in seen] == [event.message for event in late]
    # They did reach DNA's replay log (they were really delivered) but not Azur's page.
    replay = [event.message for event in window._operations.view(DNA).events]
    assert "dna-pack-9f1e.uab" in replay
    _assert_azur_page_has_nothing_of_dna(window)
    window._on_event(DNA, Event("log", "dna-pack-3ca5.uab"))
    qapp.processEvents()
    _assert_azur_page_has_nothing_of_dna(window)


def test_going_back_to_a_shows_a_progress_again(window, qapp):
    """Neighbour guard: hiding B's page must not mean DNA's progress was thrown away."""
    _start_dna_update(window)
    _open_azur_from_library(window, qapp)
    _assert_azur_page_has_nothing_of_dna(window)
    window.open_game(DNA)
    qapp.processEvents()
    assert window.game.progress.isVisible()
    assert window.game.progress.value() == 34
    assert window.game.badge.text() == "UPDATING"
    assert "3ca5.uab" in window.game.console.toPlainText()


def test_the_global_place_that_shows_dnas_update_is_the_downloads_count(window, qapp):
    """The sidebar says how many downloads run, for every page; it names no game."""
    _start_dna_update(window)
    _open_azur_from_library(window, qapp)
    _assert_azur_page_has_nothing_of_dna(window)
    assert window.downloads_button.text() == "Downloads (1)"
    assert "1 downloading" in window.downloads_button.toolTip()
    assert "Duet Night Abyss" not in window.downloads_button.text()
    assert "Duet Night Abyss" not in window.downloads_button.toolTip()
    # No other global surface names the running game either: not the title, not the footer.
    assert "Duet Night Abyss" not in window.windowTitle()
    assert window.side_status.text() == "Viewing Azur Promilia"
    # On the Downloads page itself, DNA's row is the intended global view of it.
    window.show_downloads()
    row = window.downloads.row(DNA)
    assert row is not None
    assert "Downloading 1.2 GiB of 3.5 GiB" in row.status_label.text()
    shots = os.environ.get("NADARE_2065_SHOTS")
    if shots:
        folder = Path(shots)
        folder.mkdir(parents=True, exist_ok=True)
        window.open_game(AZUR)
        qapp.processEvents()
        assert window.grab().save(str(folder / "azur-page-while-dna-updates.png"))
        window.show_downloads()
        qapp.processEvents()
        assert window.grab().save(str(folder / "downloads-page-while-dna-updates.png"))
