# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A tool run in Azur's prefix (CPDD) must see the game folder, wherever it lives (#2101).

umu starts the tool in the Steam Runtime container, which shares the home folder, ``/mnt``,
``/media`` and a few others, plus ``STEAM_COMPAT_INSTALL_PATH``; umu sets that to the folder
of the program it starts. The game itself is started from its install, so it is shared; CPDD
is started from Nadare's cache, so a game in a location such as ``/data/games`` was missing
inside the container: the ``C:\\YostarGames\\AZUPRO_JP`` link pointed nowhere and CPDD found
no game.

Sharing only the game folder was not enough: in a folder on the root disk such as ``/data``, the
container makes up the parents, so the shared game folder is a mount point in there, and Wine
reports a mount point as a reparse point, which CPDD refuses (0x410 vs 0x10).
Sharing the folder above it keeps the game folder a plain folder. The Sandbox keeps the game
folder itself, so a sandboxed patcher sees no more than before.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import azurpromilia

INSTALL_ENV = "STEAM_COMPAT_INSTALL_PATH"


@pytest.fixture(autouse=True)
def _runner_ready(monkeypatch):
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)


@pytest.fixture
def streamed(monkeypatch):
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(
        azurpromilia, "stream", lambda cmd, env, **kw: seen.append(dict(env)) or 0
    )
    return seen


def _backend(tmp_path):
    return azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))


def test_cpdd_gets_the_folder_above_the_game_as_the_install_path(tmp_path, monkeypatch, streamed):
    backend = _backend(tmp_path)
    game = tmp_path / "data" / "games" / "install"
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: (["umu-run", *args], {"WINEPREFIX": "p"})
    )
    backend.run_in_prefix([str(tmp_path / "cache" / "cpdd.exe")], game)
    assert streamed == [{"WINEPREFIX": "p", INSTALL_ENV: str(game.parent)}]


def test_a_game_folder_right_under_the_root_is_shared_itself(tmp_path, monkeypatch, streamed):
    """Never the whole root disk: a game at ``/AzurGame`` shares only that folder."""
    backend = _backend(tmp_path)
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: (["umu-run", *args], {"WINEPREFIX": "p"})
    )
    backend.run_in_prefix(["cpdd.exe"], Path("/AzurGame"))
    assert streamed[0][INSTALL_ENV] == "/AzurGame"


def test_the_game_folder_wins_over_the_tools_own_folder(tmp_path, monkeypatch, streamed):
    """Direct ``proton run`` (Flatpak) sets the program's folder: the game folder replaces it."""
    backend = _backend(tmp_path)
    game = tmp_path / "install"
    monkeypatch.setattr(
        backend,
        "_prefix_command",
        lambda args: (["proton", "run", *args], {INSTALL_ENV: str(tmp_path / "cache")}),
    )
    backend.run_in_prefix([str(tmp_path / "cache" / "cpdd.exe")], game)
    assert streamed[0][INSTALL_ENV] == str(game.parent)


def test_a_sandboxed_patcher_gets_the_game_folder_itself(tmp_path, monkeypatch, streamed):
    backend = _backend(tmp_path)
    game = tmp_path / "install"
    wrapped: list[dict[str, str]] = []
    monkeypatch.setattr(
        backend,
        "_prefix_command",
        lambda args, sandboxed=False: (["umu-run", *args], {"WINEPREFIX": "p"}),
    )

    def secure_wrap(cmd, env, **kw):
        wrapped.append(dict(env))
        return cmd, env

    monkeypatch.setattr(backend, "_secure_wrap", secure_wrap)
    backend.run_in_prefix(["x.exe"], game, sandbox=True)
    assert wrapped[0][INSTALL_ENV] == str(game)
    assert streamed[0][INSTALL_ENV] == str(game)
