# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace with the Sandbox ON: the folder the launcher picks inside it (#1979).

The publisher's launcher is a folder picker: its own "change game folder" / "Download to" can
point the game anywhere. Inside Nadare's Sandbox the home and the other drives are per-run empty
folders (``core/gamesandbox.SandboxScratch``, #2045), so a download made into ``Z:\\home\\user``
lands in a folder that is deleted when the launcher stops, while Nadare's own record and
``game.conf.dat`` stay where they were.

What this file pins down:

* Nadare never records a version it found in a folder the Sandbox only pretends to have;
* Nadare does record the version the launcher wrote into the bound game folder (the normal case);
* the next Play points the launcher back at Nadare's folder;
* and the user is told when the launcher now names another folder (that is the one thing the
  current code does not do).

The helpers of ``test_silverpalace_attack3_sandbox_visible_paths`` are reused: they ask
what a path is inside the bwrap command line Play builds.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _backend_helpers import make_context
from test_silverpalace_attack3_sandbox_visible_paths import SAME, sandbox_of, wrap_for

from nadare.core import backends, gamesandbox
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
    backend._write_game_conf("1.0.0.0")
    return backend


def _conf_text(version: str, folder: Path, prefix: Path) -> str:
    return sp.game_conf_text(version, sp.windows_path(prefix, folder), "2026-12-11")


def _binding_entries(prefix: Path) -> list:
    line = spl.binding_path(prefix).read_text(encoding="utf-8").split("\n")[0]
    return json.loads(line)


def test_a_folder_the_launcher_picks_in_the_sandbox_is_not_the_host_folder(home, prefix, game):
    """The picker offers Z:\\home\\user; inside the Sandbox that is an empty per-run folder."""
    other = home / "Games" / "Other Palace"
    other.mkdir(parents=True)
    state, host, _ro = sandbox_of(wrap_for(home, prefix, game)).resolve(other)
    assert state != SAME and host is None  # held: the Sandbox hides it (that is its job)


def test_a_folder_the_launcher_picks_in_the_sandbox_is_deleted_when_it_stops(home, prefix, game):
    """The host side of ``Z:\\home\\user\\Games`` is the run's scratch: ``cleanup`` deletes it."""
    scratch = gamesandbox.SandboxScratch.create(home=home, prefix=prefix, install_dir=game)
    try:
        picked = scratch.home_dir / "Games" / "Other Palace"  # what Z:\home\user\Games is
        picked.joinpath(*GAME_CONF_REL).parent.mkdir(parents=True)
        picked.joinpath(*GAME_CONF_REL).write_text(
            _conf_text("2.0.0.0", Path("/home/user/Games/Other Palace"), prefix),
            encoding="utf-8",
        )
        assert sp.read_game_version(picked) == "2.0.0.0"  # held: the launcher's 45 GB is here
    finally:
        scratch.cleanup()
    assert not picked.exists()  # held: and it is gone once the game stops


def test_a_version_found_in_the_sandboxs_private_folder_is_never_recorded(
    backend, home, prefix, game, tmp_path, monkeypatch
):
    """Nadare reads the host game folder, so a scratch install cannot become the record."""
    scratch = gamesandbox.SandboxScratch.create(home=home, prefix=prefix, install_dir=game)
    try:
        picked = scratch.home_dir / "Games" / "Silver Palace"
        picked.joinpath(*GAME_CONF_REL).parent.mkdir(parents=True)
        picked.joinpath(*GAME_CONF_REL).write_text(
            _conf_text("2.0.0.0", Path("/home/user/Games/Silver Palace"), prefix),
            encoding="utf-8",
        )
        assert sp.read_game_version(picked) == "2.0.0.0"
        assert sp.read_game_version(game) == "1.0.0.0"
        assert backend._adopt_launcher_version() is None  # held
        assert backend._read_version_file()["version"] == "1.0.0.0"  # held
    finally:
        scratch.cleanup()


def test_a_launcher_update_in_the_bound_game_folder_is_still_recorded(backend, game):
    """The Sandbox binds the game folder writable, so the normal launcher patch is seen."""
    game.joinpath(*GAME_CONF_REL).write_text(
        _conf_text("1.0.1.0", game, backend.prefix()), encoding="utf-8"
    )
    assert backend._adopt_launcher_version() == "1.0.1.0"  # held
    assert backend._read_version_file()["version"] == "1.0.1.0"  # held


def test_the_next_play_points_the_launcher_back_at_nadares_folder(backend, home, prefix, game):
    """A binding the launcher changed while sandboxed does not survive the next Play."""
    spl.write_binding(prefix, home / "Games" / "Other Palace")
    backend._direct_argv(backend.direct_target())
    assert _binding_entries(prefix)[0]["SilverPalacerPath"] == sp.windows_path(prefix, game)  # held


def test_the_user_is_told_the_launcher_now_points_at_another_folder(backend, home, prefix, game):
    """A download into the Sandbox's empty home is thrown away: the player must hear about it.

    The launcher only writes its binding when the player picks a folder in it, so a binding that
    names another folder means the launcher is about to install/update somewhere Nadare did not
    bind. Nothing in the code reads it back after the launcher exits: the page keeps saying the
    game is at Nadare's folder, the 45 GB is lost with the run, and the next Play silently
    re-points the launcher, which offers the whole download again.
    """
    said: list[str] = []
    backend.info = lambda text, **_kw: said.append(str(text))  # type: ignore[method-assign]
    spl.write_binding(prefix, home / "Games" / "Other Palace")  # what the launcher writes
    backend._adopt_after_launcher_exit()
    backend._direct_argv(backend.direct_target())
    hinted = [
        line
        for line in said
        if "Other Palace" in line or "Sandbox" in line or "game folder" in line
    ]
    assert hinted, f"nothing was said about the launcher's folder; the log was {said}"
