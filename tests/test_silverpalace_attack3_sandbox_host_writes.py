# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace with the Sandbox ON: the files the launcher keeps for itself (#1979).

The publisher's launcher keeps its settings, its self-update and the binding that says where the
game is under the Wine user's ``AppData``. That folder is inside the prefix, which the Sandbox
binds writable, so those files survive a launch — unless a link in the prefix points at the home
folder, which the Sandbox replaces with an empty per-run folder (Wine links Documents, Desktop
and the rest of the user's folders to ``$HOME`` by default).

The other half of this file is the opposite direction: the game folder is bound writable, so the
running game can put a link in it, and Nadare then writes ``game.conf.dat`` on the host through
that link — outside the folder the Sandbox was told to show.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context
from test_silverpalace_attack3_sandbox_visible_paths import PRIVATE, SAME, sandbox_of, wrap_for

from nadare.core import backends
from nadare.core import silverpalace_launcher as spl
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"
GAME_CONF_REL = ("SDKGamedata", "Version", "game.conf.dat")


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home" / "user"


@pytest.fixture
def prefix(home):
    root = home / ".local/share/nadare/profiles/sp/prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


@pytest.fixture
def game(home):
    folder = home / "Games" / "Silver Palace"
    folder.mkdir(parents=True)
    (folder / "SilverPalaceClient.exe").write_bytes(b"MZ")
    return folder


@pytest.fixture
def backend(tmp_path, prefix, game, monkeypatch):
    backend = backends.get(KIND)(
        make_context(
            tmp_path, KIND, {"prefix": str(prefix), "install_dir": str(game), "secure_mode": True}
        )
    )
    monkeypatch.setattr(spl, "ensure_launcher", lambda pfx, **_kw: pfx)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    return backend


def test_the_launchers_own_settings_survive_a_sandboxed_run(home, prefix, game):
    """AppData/Roaming is inside the prefix, which is bound writable: the settings stay."""
    spl.write_binding(prefix, game)  # creates .../AppData/Roaming/SilverPalaceLauncherGlobal
    settings = spl.binding_path(prefix).parent
    state, host, read_only = sandbox_of(wrap_for(home, prefix, game)).resolve(settings)
    assert state == SAME and host == settings.resolve() and read_only is False  # held
    # The self-update lands in the launcher's own folder under Program Files, same prefix.
    launcher_dir = spl.launcher_dir(prefix)
    launcher_dir.mkdir(parents=True)
    state, _host, read_only = sandbox_of(wrap_for(home, prefix, game)).resolve(launcher_dir)
    assert state == SAME and read_only is False  # held


def test_a_settings_folder_linked_to_the_home_is_refused_not_written_through(home, prefix, game):
    """A link there would make the launcher's settings vanish with the Sandbox's empty home."""
    outside = home / ".roaming-in-the-home"
    outside.mkdir()
    roaming = spl.binding_path(prefix).parent.parent
    roaming.parent.mkdir(parents=True, exist_ok=True)
    roaming.symlink_to(outside, target_is_directory=True)
    with pytest.raises(spl.SilverPalaceLauncherError):
        spl.write_binding(prefix, game)
    assert list(outside.iterdir()) == []  # held: nothing was written outside the prefix


def test_a_wine_home_link_in_the_prefix_points_at_the_private_home(home, prefix, game):
    """Wine links Documents/Desktop to $HOME; inside the Sandbox that is the run's empty home."""
    documents = home / "Documents"
    documents.mkdir()
    link = prefix / "drive_c" / "users" / "steamuser" / "Documents"
    link.symlink_to(documents, target_is_directory=True)
    state, _host, _ro = sandbox_of(wrap_for(home, prefix, game)).resolve(link)
    assert state == PRIVATE  # held: what a launcher keeps there is thrown away with the run


def test_the_version_file_is_not_written_through_a_link_in_the_game_folder(backend, home, game):
    """The game may plant a link in its own folder; Nadare's host-side write must not follow it.

    ``SDKGamedata`` is in the bound game folder, which the Sandboxed game can write, while
    ``_write_game_conf`` runs on the host. A link to the user's key folder makes every sync and
    every Play create ``Version/game.conf.dat`` there.
    """
    keys = home / ".ssh"
    keys.mkdir()
    (game / "SDKGamedata").symlink_to(keys, target_is_directory=True)
    backend._write_game_conf("1.0.0.0")
    escaped = sorted(str(p) for p in keys.rglob("*"))
    assert escaped == [], f"Nadare wrote outside the game folder: {escaped}"


def test_a_version_read_through_a_link_in_the_game_folder_is_not_trusted(backend, game):
    """The same link, read side: a foreign version file would be adopted as the install's.

    ``read_game_conf`` refuses a link at the file itself but follows a link at
    ``SDKGamedata``/``Version``, so a game can point Nadare at a file it did not write — and a
    higher version there is then recorded as the game's, which makes every later Update say
    "already at 9.9.9.9".
    """
    elsewhere = game.parent / "foreign"
    conf = elsewhere / "Version" / "game.conf.dat"
    conf.parent.mkdir(parents=True)
    conf.write_text(sp.game_conf_text("9.9.9.9", "Z:\\foreign", "2026-12-11"), encoding="utf-8")
    (game / "SDKGamedata").symlink_to(elsewhere, target_is_directory=True)
    assert sp.read_game_version(game) is None, "a file reached through a link is not the game's"
    assert backend._launcher_version_ahead() is None
