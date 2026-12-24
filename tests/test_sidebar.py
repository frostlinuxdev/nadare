# SPDX-License-Identifier: GPL-3.0-or-later
"""Offscreen tests for the sidebar's game list.

Every game in the library appears in the sidebar: running first, then installed
(or updatable) games, then the rest, each alphabetical; status results reorder rows live.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication  # noqa: F401
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.gui.main_window import PAGE_GAME, MainWindow


@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    """A window with three profiles and a controller that never runs a backend."""
    from nadare.gui import workers

    monkeypatch.setattr(
        workers.BackendController,
        "start",
        lambda self, profile, operation, payload=None: True,
    )
    config = Config.load(tmp_path / "config.json")
    config.add_profile("alpha", backend="wine", title="Alpha")
    config.add_profile("beta", backend="wine", title="Beta")
    config.add_profile("gamma", backend="wine", title="Gamma")
    win = MainWindow(config)
    qtbot.addWidget(win)
    return win


def test_every_library_game_is_listed_installed_ones_first(window):
    window._on_result("alpha", "status", Status("not_installed"))
    window._on_result("beta", "status", Status("installed"))
    window._on_result("gamma", "status", Status("error"))

    assert window.sidebar_games.profiles() == ["beta", "alpha", "gamma"]
    assert all(window.sidebar_games.row(name) is not None for name in ("alpha", "beta", "gamma"))


def test_games_are_listed_before_any_status_is_known(window):
    # Nothing has reported yet (the first probe is still running): no game may be missing.
    assert window.sidebar_games.profiles() == ["alpha", "beta", "gamma"]


def test_status_change_reorders_rows_but_never_drops_one(window):
    window._on_result("alpha", "status", Status("not_installed"))
    window._on_result("beta", "status", Status("installed"))
    assert window.sidebar_games.profiles() == ["beta", "alpha", "gamma"]

    window._on_result("alpha", "status", Status("installed"))
    assert window.sidebar_games.profiles() == ["alpha", "beta", "gamma"]

    window._on_result("alpha", "status", Status("not_installed"))
    assert window.sidebar_games.profiles() == ["beta", "alpha", "gamma"]


def test_a_game_added_to_the_library_shows_at_once_even_if_not_installed(window):
    window.config.add_profile("delta", backend="wine", title="Delta")
    window.refresh_library()

    assert "delta" in window.sidebar_games.profiles()
    row = window.sidebar_games.row("delta")
    assert row is not None and row.dot.isHidden()  # no running or update dot


def test_removing_a_game_still_removes_its_row(window):
    assert window.sidebar_games.row("beta") is not None
    del window.config.profiles["beta"]
    window.refresh_library()

    assert window.sidebar_games.profiles() == ["alpha", "gamma"]


def test_running_games_sort_first_then_alphabetically(window):
    window._on_result("gamma", "status", Status("installed"))
    window._on_result("alpha", "status", Status("installed"))
    window._on_result("beta", "status", Status("running", running=True))

    assert window.sidebar_games.profiles() == ["beta", "alpha", "gamma"]


def test_initial_profile_probe_passes_one_shared_proc_round(window, monkeypatch):
    started = []
    monkeypatch.setattr(
        window,
        "_start",
        lambda profile, operation, payload=None, silent=False: started.append(
            (profile, operation, payload, silent)
        ) or True,
    )
    # The window probed its profiles when it was built; start this round clean so
    # the new startup cap does not see those slots as taken (#388 F-07).
    window._probe_queue.clear()
    window._probe_active.clear()
    window._current_profile = ""

    window._probe_all()

    assert len(started) == 3
    assert all(operation == "status" and silent for _, operation, _, silent in started)
    assert started[0][2] is not None
    assert all(payload is started[0][2] for _, _, payload, _ in started)


def test_running_and_update_dots(window):
    window._on_result("alpha", "status", Status("running", running=True))
    running = window.sidebar_games.row("alpha")
    assert running is not None
    assert running.dot.property("kind") == "running"
    assert not running.dot.isHidden()

    window._on_result("beta", "status", Status("installed", data={"update_available": True}))
    update = window.sidebar_games.row("beta")
    assert update is not None
    assert update.dot.property("kind") == "update"
    assert not update.dot.isHidden()


def test_sidebar_decodes_icons_off_the_gui_thread(window, tmp_path):
    import threading

    from PyQt6.QtGui import QColor, QImage

    cover = tmp_path / "cover.png"
    image = QImage(320, 480, QImage.Format.Format_RGB32)
    image.fill(QColor("steelblue"))
    assert image.save(str(cover))

    sidebar = window.sidebar_games
    loader = sidebar._images
    main_thread = threading.get_ident()
    decode_threads = []
    original_decode = loader._decode

    def record_thread(*args, **kwargs):
        decode_threads.append(threading.get_ident())
        return original_decode(*args, **kwargs)

    loader._decode = record_thread
    sidebar.set_profiles(
        {"alpha": {"backend": "wine", "title": "Alpha", "icon": str(cover)}},
        {"alpha": Status("installed")},
    )
    loader.wait()

    row = sidebar.row("alpha")
    assert row is not None and not row.icon.pixmap().isNull()
    assert decode_threads and all(thread_id != main_thread for thread_id in decode_threads)


def test_click_opens_the_game_page(window, qtbot):
    window.show()
    window.show_library()
    window._on_result("alpha", "status", Status("installed"))
    qtbot.wait(10)

    row = window.sidebar_games.row("alpha")
    assert row is not None
    qtbot.mouseClick(row, Qt.MouseButton.LeftButton)

    assert window._current_profile == "alpha"
    assert window.stack.currentIndex() == PAGE_GAME
    assert row.property("active") == "true"


def test_click_that_rebuilds_rows_does_not_crash(window, qtbot):
    window.show()
    window.show_library()
    window._on_result("alpha", "status", Status("installed"))
    qtbot.wait(10)

    row = window.sidebar_games.row("alpha")
    assert row is not None
    # Opening a game can trigger a synchronous status refresh that rebuilds the
    # list while the row's mouse handler is still on the stack.
    row.clicked.connect(
        lambda _profile: window.sidebar_games.set_status(
            "alpha", Status("running", running=True)
        )
    )
    qtbot.mouseClick(row, Qt.MouseButton.LeftButton)

    assert window.stack.currentIndex() == PAGE_GAME
    assert window.sidebar_games.row("alpha") is row


def test_busy_dialog_only_for_foreground_operations(window, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    dialogs: list[tuple] = []
    monkeypatch.setattr(window.controller, "start", lambda *a, **k: False)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: dialogs.append(a))

    window._start("alpha", "launch")
    assert len(dialogs) == 1

    # A background refresh that loses the race is skipped silently.
    window._start("alpha", "status", silent=True)
    assert len(dialogs) == 1


def test_active_row_follows_open_game(window):
    window._on_result("alpha", "status", Status("installed"))
    window._on_result("beta", "status", Status("installed"))
    window.open_game("alpha")
    assert window.sidebar_games.row("alpha").property("active") == "true"
    assert window.sidebar_games.row("beta").property("active") == "false"

    window.open_game("beta")
    assert window.sidebar_games.row("beta").property("active") == "true"
    assert window.sidebar_games.row("alpha").property("active") == "false"


def test_nikke_wide_logo_keeps_both_ends_in_the_sidebar(tmp_path, qapp):
    from PyQt6.QtGui import QColor, QImage

    from nadare.gui.sidebar import SidebarGames, icon_pixmap

    logo = QImage(120, 30, QImage.Format.Format_RGB32)
    logo.fill(QColor("white"))
    for y in range(30):
        for x in range(30):
            logo.setPixelColor(x, y, QColor("red"))
            logo.setPixelColor(119 - x, y, QColor("blue"))
    path = tmp_path / "wide.png"
    assert logo.save(str(path))
    profile = {"backend": "launcher-nikke", "title": "NIKKE", "logo": str(path)}
    side = SidebarGames()
    side.set_profiles({"nikke": profile})
    side._images.wait()
    for pixmap in (side.row("nikke").icon.pixmap(), icon_pixmap(profile, "NIKKE")):
        image = pixmap.toImage()
        middle = image.height() // 2
        assert image.pixelColor(3, middle) == QColor("red")
        assert image.pixelColor(image.width() - 4, middle) == QColor("blue")


@pytest.mark.parametrize("key", [None, Qt.Key.Key_Menu, Qt.Key.Key_F10])
def test_row_context_menu(qtbot, key):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu

    from nadare.gui.sidebar import SidebarGames

    games = SidebarGames()
    qtbot.addWidget(games)
    pinned = key is not None
    status = Status("not_installed" if pinned else "installed")
    games.set_profiles({"g": {"favourite": pinned}}, {"g": status})
    row = games.row("g")
    opened = []
    if key:
        qtbot.keyClick(row, key, Qt.KeyboardModifier.ShiftModifier if key == Qt.Key.Key_F10
                       else Qt.KeyboardModifier.NoModifier)
    else:
        QApplication.sendEvent(row, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint()))
    menu = games.findChild(QMenu)
    assert menu and menu.isVisible()
    assert menu.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    expected = [] if pinned else [("Play", "play_game", ("g",))]
    expected.extend([
        ("Open", "open_game", ("g",)),
        ("Uninstall or remove…", "remove_game", ("g",)),
        ("Remove from favourites" if pinned else "Add to favourites",
         "favourite_toggled", ("g", not pinned)),
    ])
    for action, (title, signal, args) in zip(menu.actions(), expected, strict=True):
        assert action.text() == title
        getattr(games, signal).connect(lambda *values, name=signal: opened.append((name, values)))
        action.trigger()
        assert opened.pop() == (signal, args)
    menu.close()
