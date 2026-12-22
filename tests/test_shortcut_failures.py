# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A shortcut Nadare cannot change is a warning: it never stops a removal, and an account
without any Steam shortcut is not a problem at all."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from nadare import app
from nadare.core import gameicons, removal, shortcuts
from nadare.core.config import Config


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for key, rel in (("DATA", ".local/share"), ("CONFIG", ".config"),
                     ("STATE", ".local/state"), ("CACHE", ".cache")):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(home / rel))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(shortcuts, "steam_running", lambda **_k: False)
    steam = home / ".local/share/Steam/userdata/7/config"
    steam.mkdir(parents=True)
    cfg = Config.load(tmp_path / "config.json")
    game = tmp_path / "game"
    game.mkdir()
    cfg.add_profile("pgr", backend="direct-pgr", title="PGR", install_dir=str(game))
    cfg.add_profile("other", backend="wine", title="Other")
    cfg.save()
    return cfg, tmp_path / "apps", steam / "shortcuts.vdf"


def _refuse(monkeypatch, name: str) -> None:
    """``name`` sits in a folder that cannot be written (a managed or read-only home)."""
    unlink, write = Path.unlink, shortcuts._atomic_write_bytes

    def no_unlink(self, *args, **kwargs):
        if self.name == name:
            raise PermissionError(13, "Permission denied", str(self))
        return unlink(self, *args, **kwargs)

    def no_write(path, data, mode):
        if Path(path).name == name:
            raise PermissionError(13, "Permission denied", str(path))
        return write(path, data, mode)

    monkeypatch.setattr(Path, "unlink", no_unlink)
    monkeypatch.setattr(shortcuts, "_atomic_write_bytes", no_write)


def test_a_menu_entry_that_cannot_go_does_not_stop_the_removal(world, monkeypatch):
    cfg, apps, _vdf = world
    (entry,) = shortcuts.install_desktop_entry("pgr", "PGR", applications_dir=apps, argv=["n"])
    _refuse(monkeypatch, entry.name)
    result = removal.remove_game(cfg, "pgr", applications_dir=apps)
    assert "pgr" not in cfg.profiles
    assert any(str(entry) in w for w in result.warnings), result.warnings


def test_one_entry_that_cannot_go_does_not_keep_the_others(world, monkeypatch, tmp_path):
    cfg, apps, _vdf = world
    desk = tmp_path / "desk"
    menu, on_desktop = shortcuts.install_desktop_entry(
        "pgr", "PGR", applications_dir=apps, desktop_dir=desk, argv=["n"]
    )
    unlink = Path.unlink

    def no_unlink(self, *args, **kwargs):
        if self == menu:
            raise PermissionError(13, "Permission denied", str(self))
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", no_unlink)
    result = removal.remove_game(cfg, "pgr", applications_dir=apps, desktop_dir=desk)
    assert not on_desktop.exists()
    assert result.shortcuts_removed == [on_desktop]


def test_a_steam_file_that_cannot_be_written_does_not_stop_the_removal(world, monkeypatch):
    cfg, apps, vdf = world
    shortcuts.add_steam_shortcut(vdf, "pgr", "PGR", ["/opt/nadare"])
    _refuse(monkeypatch, vdf.name)
    result = removal.remove_game(cfg, "pgr", applications_dir=apps)
    assert "pgr" not in cfg.profiles
    assert any(str(vdf) in w for w in result.warnings), result.warnings


def test_an_account_without_steam_shortcuts_gives_no_warning(world):
    cfg, _apps, vdf = world
    assert shortcuts.find_steam_shortcut_files() == [vdf] and not vdf.exists()
    result = shortcuts.refresh_steam_shortcuts(cfg.profiles, argv=["/opt/nadare"])
    assert result == {"updated": [], "removed": [], "warnings": []}
    assert not vdf.exists()


def test_the_icon_stays_while_a_steam_file_cannot_be_read(world, monkeypatch):
    _cfg, apps, vdf = world
    shortcuts.install_desktop_entry("pgr", "PGR", applications_dir=apps, argv=["n"])
    vdf.write_bytes(b"\x00shortcuts\x00\x00cut off")
    dropped: list[str] = []
    monkeypatch.setattr(gameicons, "remove", dropped.append)
    assert shortcuts.remove_desktop_entries("pgr", applications_dir=apps)
    assert dropped == []


def test_the_command_says_when_a_shortcut_stays(world, monkeypatch, capsys):
    cfg, _apps, vdf = world
    shortcuts.add_steam_shortcut(vdf, "pgr", "PGR", ["/opt/nadare"])
    _refuse(monkeypatch, vdf.name)
    monkeypatch.setattr(app, "_desktop_dir", lambda: None)
    args = argparse.Namespace(shortcut_action="remove", profile="pgr")
    assert app._run_shortcut(args, cfg) == 1
    out = capsys.readouterr()
    assert str(vdf) in out.err
    assert "no shortcuts" not in out.out
