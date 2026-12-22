# SPDX-License-Identifier: GPL-3.0-or-later

import pytest

from nadare.core import shortcuts

PREFIX = "WINEDLLOVERRIDES=dxgi=n,b SteamDeck=0 %command% "
APP = ["/games/Nadare.AppImage"]
FLATPAK = ["flatpak", "run", shortcuts.FLATPAK_ID]


@pytest.fixture
def shortcut(tmp_path, monkeypatch):
    path = tmp_path / "shortcuts.vdf"
    monkeypatch.setattr(shortcuts, "steam_running", lambda: False)
    monkeypatch.setattr(shortcuts, "find_steam_shortcut_files", lambda: [path])
    monkeypatch.setattr(shortcuts, "_host_exists", lambda path: False)
    monkeypatch.setattr(shortcuts, "_host_home", lambda: tmp_path)

    def create(argv):
        assert shortcuts.add_steam_shortcut(path, "one", "One", argv, icon="game.png")
        (entry,) = shortcuts.vdf_loads(path.read_bytes())
        entry["LaunchOptions"] = PREFIX + entry["LaunchOptions"]
        path.write_bytes(shortcuts.vdf_dumps([entry]))
        return path

    return create


def test_repair_title_preserves_prefix(shortcut):
    path = shortcut(APP)
    assert shortcuts.add_steam_shortcut(path, "one", "New", APP, icon="game.png")
    (entry,) = shortcuts.vdf_loads(path.read_bytes())
    assert entry["LaunchOptions"] == PREFIX + 'launch -p "one"'
    assert shortcuts._steam_shortcut_profile(entry) == "one"
    assert shortcuts.installed_steam_shortcuts() == [(path, "one", "New")]


def test_prefixed_add_does_not_write(shortcut, monkeypatch):
    path = shortcut(APP)
    monkeypatch.setattr(shortcuts, "_write_shortcuts", lambda *_: pytest.fail("rewritten"))
    assert not shortcuts.add_steam_shortcut(path, "one", "One", APP, icon="game.png")


@pytest.mark.parametrize("legacy", [False, True], ids=["appimage", "flatpak"])
def test_refresh_keeps_wrapper(shortcut, monkeypatch, legacy):
    path = shortcut(FLATPAK if legacy else APP + ["--old"])
    monkeypatch.setattr(shortcuts, "_host_exists", lambda path: True)
    new = FLATPAK if legacy else ["/new/Nadare.AppImage"]
    result = shortcuts.refresh_steam_shortcuts({"one": {"title": "One"}}, argv=new)
    assert result["updated"] == [path]
    (entry,) = shortcuts.vdf_loads(path.read_bytes())
    assert entry["Exe"] == ('"/usr/bin/flatpak"' if legacy else '"/new/Nadare.AppImage"')
    assert entry["LaunchOptions"] == PREFIX + shortcuts._steam_launch_options("one", new)
