# SPDX-License-Identifier: GPL-3.0-or-later
"""Two builds syncing one game folder see each other's lock (audit 11-30, P09 F1).

The install lock lived only in ``$XDG_STATE_HOME``. The Flatpak's is ``~/.var/app/...``, so an
AppImage and the Flatpak (or a second user, or ``sudo``) syncing the same game folder each got
their own lock and wrote the same ``.part`` files at once. The game folder itself is the one
place both see: an existing folder is now also locked itself (``flock`` on the folder).
"""

from __future__ import annotations

import pytest

from nadare.core import installlock


class Busy(Exception):
    pass


class Broken(Exception):
    pass


def _hold(folder):
    return installlock.hold(folder, Broken, "busy", Busy)


def test_a_second_build_with_its_own_state_dir_is_refused(tmp_path, monkeypatch):
    game = tmp_path / "Games" / "BD2"
    game.mkdir(parents=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "appimage-state"))
    with _hold(game):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "flatpak-state"))
        with pytest.raises(Busy), _hold(game):
            pass
    with _hold(game):  # released: the next sync goes
        pass


def test_a_folder_not_made_yet_is_not_created_by_the_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    game = tmp_path / "Games" / "New"
    with _hold(game):
        pass
    assert not game.exists()


def test_an_unwritable_game_folder_falls_back_to_the_state_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    game = tmp_path / "ro"
    game.mkdir()
    game.chmod(0o555)
    try:
        with _hold(game):
            pass
    finally:
        game.chmod(0o755)


def test_the_lock_leaves_nothing_in_the_game_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    game = tmp_path / "game"
    game.mkdir()
    with _hold(game):
        pass
    assert list(game.iterdir()) == []
