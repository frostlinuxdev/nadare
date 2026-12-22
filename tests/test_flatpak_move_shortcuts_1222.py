# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""After the move to the Flatpak the games' shortcuts have to start the Flatpak.

The AppImage usually stays on disk, so the repair of dead shortcuts (#1876) leaves them alone,
and each one starts a Nadare that has no games any more.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare.core import flatpakmove, paths, shortcuts
from nadare.core.config import Config
from tests.test_1353_move_to_flatpak import APP, FakeFlatpak


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home with one game that has a menu, a desktop and a Steam shortcut to an AppImage."""
    home = tmp_path / "home"
    for key, rel in (("DATA", ".local/share"), ("CONFIG", ".config"),
                     ("STATE", ".local/state"), ("CACHE", ".cache")):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(home / rel))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    desktop = home / "Desktop"
    desktop.mkdir(parents=True)
    monkeypatch.setattr(shortcuts, "desktop_dir", lambda: desktop)
    monkeypatch.setattr(shortcuts, "steam_running", lambda **_k: False)
    appimage = home / "Apps" / "Nadare.AppImage"
    appimage.parent.mkdir()
    appimage.write_text("x")
    monkeypatch.setenv("APPIMAGE", str(appimage))
    vdf = home / ".local/share/Steam/userdata/7/config/shortcuts.vdf"
    vdf.parent.mkdir(parents=True)
    monkeypatch.setattr(
        shortcuts, "find_steam_shortcut_files", lambda: [vdf] if vdf.exists() else []
    )
    game = paths.profiles_dir() / "pgr" / "game"
    game.mkdir(parents=True)
    cfg = Config.load(paths.config_file())
    cfg.add_profile("pgr", backend="direct-pgr", title="PGR", install_dir=str(game))
    cfg.save()
    made = shortcuts.install_desktop_entry("pgr", "PGR", desktop_dir=desktop)
    shortcuts.add_steam_shortcut(vdf, "pgr", "PGR", argv=[str(appimage)])
    assert all(str(appimage) in path.read_text() for path in made) and len(made) == 2
    return cfg, home, made, vdf


def _starts_the_flatpak(entry: Path) -> bool:
    text = entry.read_text()
    return f"Exec=flatpak run {APP} launch -p pgr" in text and f"Icon={APP}" in text


def _steam(vdf: Path) -> dict:
    (entry,) = shortcuts.vdf_loads(vdf.read_bytes(), strict=True)
    return entry


def test_menu_desktop_and_steam_follow_the_games(world):
    cfg, home, made, vdf = world
    flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    assert all(_starts_the_flatpak(entry) for entry in made)
    entry = _steam(vdf)
    assert "flatpak" in entry["Exe"] and f"run {APP}" in entry["LaunchOptions"]


def test_a_running_steam_is_left_alone_and_the_player_is_told(world, monkeypatch):
    cfg, home, made, vdf = world
    before = vdf.read_bytes()
    monkeypatch.setattr(shortcuts, "steam_running", lambda **_k: True)
    notes = flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    assert vdf.read_bytes() == before
    assert all(_starts_the_flatpak(entry) for entry in made)
    assert any("Steam" in n and f"flatpak run {APP} shortcut refresh" in n for n in notes)


def test_a_move_finished_at_the_next_start_updates_them_too(world, monkeypatch):
    cfg, home, made, vdf = world

    def killed(name, action):
        action()
        if name == "data":
            raise KeyboardInterrupt

    monkeypatch.setattr(flatpakmove, "_step", killed)
    with pytest.raises(KeyboardInterrupt):
        flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    assert flatpakmove.finish_interrupted(home=home)
    assert all(_starts_the_flatpak(entry) for entry in made)
    assert "flatpak" in _steam(vdf)["Exe"]


def test_a_shortcut_that_cannot_be_written_never_stops_the_move(world, monkeypatch):
    cfg, home, _made, _vdf = world

    def broken(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(shortcuts, "refresh_desktop_entries", broken)
    notes = flatpakmove.move(cfg, home=home, run=FakeFlatpak())
    assert (flatpakmove.targets(home)[1] / "config.json").exists()
    assert any("shortcut refresh" in note for note in notes)


def test_no_shortcuts_no_extra_note(world):
    cfg, home, made, vdf = world
    for entry in [*made, vdf]:
        entry.unlink()
    assert len(flatpakmove.move(cfg, home=home, run=FakeFlatpak())) == 1
