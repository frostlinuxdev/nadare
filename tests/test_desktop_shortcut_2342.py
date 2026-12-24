# SPDX-License-Identifier: GPL-3.0-or-later
"""The game page puts a game on the desktop and takes it off again (#2342).

``nadare shortcut add --desktop`` could already do it; the More menu could not. The desktop
entry is separate from the app-menu one: adding or removing either one leaves the other alone.
"""

import os

import pytest
from PyQt6.QtWidgets import QApplication

from nadare.core import gameicons, shortcuts
from nadare.core.config import Config
from nadare.gui.game_view import GameView
from nadare.gui.main_window import MainWindow
from nadare.gui.main_window_parts import shortcuts as gui_shortcuts


@pytest.fixture
def apps(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(shortcuts.sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(shortcuts, "launcher_argv", lambda *a, **k: ["/usr/bin/nadare"])
    monkeypatch.setattr(shortcuts, "installed_steam_shortcuts", lambda *a, **k: [])
    return tmp_path / "data" / "applications"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    path = tmp_path / "Schreibtisch"  # a localized Desktop folder, as xdg-user-dir reports it
    monkeypatch.setattr(shortcuts, "desktop_dir", lambda: path)
    gui_shortcuts.desktop_folder.cache_clear()
    yield path
    gui_shortcuts.desktop_folder.cache_clear()


@pytest.fixture
def config(tmp_path):
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("ark", backend="wine", title="Arknights")
    cfg.add_profile("other", backend="wine")
    return cfg


def _entries(folder):
    return sorted(p.name for p in folder.glob("nadare-*.desktop")) if folder.is_dir() else []


# ---- the actions (no Qt) ------------------------------------------------------------------


def test_add_to_the_desktop_writes_only_there_and_remove_takes_it_off(config, apps, desk):
    ok, text = gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")
    assert ok and "desktop" in text and "Arknights" in text
    assert _entries(desk) == ["nadare-ark.desktop"]
    assert _entries(apps) == []  # the app menu is a separate choice
    entry = desk / "nadare-ark.desktop"
    assert "Name=Arknights" in entry.read_text()
    assert os.stat(entry).st_mode & 0o111  # file managers launch only executable entries
    assert gui_shortcuts.on_desktop("ark") is True
    assert gui_shortcuts.on_desktop("other") is False
    assert gui_shortcuts.shortcut_state("ark") == (False, False)

    ok, text = gui_shortcuts.apply_shortcut(config, "ark", "desktop-remove")
    assert ok and "desktop" in text
    assert _entries(desk) == []
    assert gui_shortcuts.on_desktop("ark") is False


def test_desktop_and_app_menu_do_not_remove_each_other(config, apps, desk):
    assert gui_shortcuts.apply_shortcut(config, "ark", "menu-add")[0]
    assert gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")[0]
    assert _entries(apps) == ["nadare-ark.desktop"] and _entries(desk) == ["nadare-ark.desktop"]

    assert gui_shortcuts.apply_shortcut(config, "ark", "desktop-remove")[0]
    assert _entries(apps) == ["nadare-ark.desktop"] and _entries(desk) == []

    assert gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")[0]
    assert gui_shortcuts.apply_shortcut(config, "ark", "menu-remove")[0]
    assert _entries(apps) == [] and _entries(desk) == ["nadare-ark.desktop"]


def test_the_icon_stays_while_another_entry_still_uses_it(config, apps, desk, monkeypatch):
    removed = []
    monkeypatch.setattr(gameicons, "remove", lambda profile: removed.append(profile))
    gui_shortcuts.apply_shortcut(config, "ark", "menu-add")
    gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")

    gui_shortcuts.apply_shortcut(config, "ark", "menu-remove")
    assert removed == []  # the desktop entry still points at the icon
    gui_shortcuts.apply_shortcut(config, "ark", "desktop-remove")
    assert removed == ["ark"]


def test_removing_when_not_on_the_desktop_says_so(config, apps, desk):
    ok, text = gui_shortcuts.apply_shortcut(config, "ark", "desktop-remove")
    assert ok and "was not on the desktop" in text


def test_a_desktop_file_that_is_not_ours_is_kept(config, apps, desk):
    desk.mkdir(parents=True)
    foreign = desk / "nadare-ark.desktop"
    foreign.write_text("[Desktop Entry]\nName=Someone else\n")
    ok, _ = gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")
    assert ok
    assert foreign.read_text() == "[Desktop Entry]\nName=Someone else\n"
    assert gui_shortcuts.on_desktop("ark") is True  # under the hashed name
    gui_shortcuts.apply_shortcut(config, "ark", "desktop-remove")
    assert _entries(desk) == ["nadare-ark.desktop"]  # only ours went


def test_an_unwritable_desktop_is_reported_not_raised(config, apps, desk, monkeypatch):
    def boom(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(shortcuts.atomicfile, "write", boom)
    ok, text = gui_shortcuts.apply_shortcut(config, "ark", "desktop-add")
    assert not ok and "did not work" in text


def test_the_desktop_folder_is_asked_once(desk, monkeypatch):
    calls = []
    monkeypatch.setattr(shortcuts, "desktop_dir", lambda: calls.append(1) or desk)
    gui_shortcuts.desktop_folder.cache_clear()
    gui_shortcuts.on_desktop("ark")
    gui_shortcuts.on_desktop("ark")
    assert len(calls) == 1  # xdg-user-dir runs once, not on every menu open


# ---- core: the desktop only ---------------------------------------------------------------


def test_core_desktop_only_install_and_remove_leave_the_menu_alone(tmp_path, apps):
    menu, desktop = tmp_path / "menu", tmp_path / "desk"
    menu.mkdir()
    (menu / "nadare-ark.desktop").write_text("[Desktop Entry]\nX-Nadare-Profile=ark\n")
    written = shortcuts.install_desktop_entry(
        "ark", "Arknights", applications_dir=menu, desktop_dir=desktop, menu=False
    )
    assert written == [desktop / "nadare-ark.desktop"]
    assert (menu / "nadare-ark.desktop").read_text() == "[Desktop Entry]\nX-Nadare-Profile=ark\n"
    removed = shortcuts.remove_desktop_entries(
        "ark", applications_dir=menu, desktop_dir=desktop, menu=False
    )
    assert removed == [desktop / "nadare-ark.desktop"]
    assert (menu / "nadare-ark.desktop").is_file()


def test_core_desktop_only_needs_a_desktop_folder():
    with pytest.raises(ValueError):
        shortcuts.install_desktop_entry("ark", "Arknights", menu=False)


# ---- the game page menu -------------------------------------------------------------------


@pytest.fixture
def view():
    QApplication.instance() or QApplication([])
    v = GameView()
    yield v
    v.deleteLater()


def _texts(view):
    return [a.text() for a in view.shortcut_menu.actions() if not a.isSeparator()]


def test_the_more_menu_offers_add_to_desktop_and_flips_to_remove(view):
    state = {"value": False}
    view.shortcut_state = lambda profile: (False, False)
    view.desktop_state = lambda profile: state["value"]
    view._profile = "ark"
    view.more_menu.aboutToShow.emit()
    texts = _texts(view)
    assert "Add to desktop" in texts
    # Next to the app menu entry, before Steam.
    assert (
        texts.index("Add to app menu") < texts.index("Add to desktop") < texts.index("Add to Steam")
    )
    state["value"] = True
    view.more_menu.aboutToShow.emit()
    assert "Remove from desktop" in _texts(view)


def test_choosing_the_desktop_entry_emits_the_action(view):
    view.shortcut_state = lambda profile: (False, False)
    view.desktop_state = lambda profile: True
    view._profile = "ark"
    view.more_menu.aboutToShow.emit()
    got = []
    view.shortcut_requested.connect(lambda p, a: got.append((p, a)))
    view.desktop_shortcut_action.trigger()
    assert got == [("ark", "desktop-remove")]


def test_main_window_puts_the_game_on_the_desktop(tmp_path, monkeypatch, apps, desk):
    app = QApplication.instance() or QApplication([])
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("ark", backend="wine", title="Arknights")
    monkeypatch.setattr(MainWindow, "_probe_all", lambda self: None)
    win = MainWindow(cfg)
    monkeypatch.setattr(win, "_confirm_close", lambda: True)
    told = []
    monkeypatch.setattr(win, "_tell_shortcut", lambda ok, text: told.append((ok, text)))
    win.game.shortcut_requested.emit("ark", "desktop-add")
    assert told and told[0][0] is True
    assert win.game.desktop_state("ark") is True
    win.close()
    win.deleteLater()
    app.processEvents()
