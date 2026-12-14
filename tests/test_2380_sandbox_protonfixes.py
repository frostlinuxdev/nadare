# SPDX-License-Identifier: GPL-3.0-or-later
"""#2380: the Flatpak's Sandbox runs a game's protonfixes, as umu does.

protonfixes ships inside the Proton runner and runs only for ``proton waitforexitandrun``
with ``STEAM_COMPAT_DATA_PATH`` set; it picks the game's fix by ``UMU_ID``. The Sandbox
path in the Flatpak runs Proton directly, and ran the game with ``proton run``, so no game
got its fix there (NIKKE's NVAPI one included).

Only the game command changes. Helpers (wineboot, installers, sign-in helpers) keep
``run``: ``waitforexitandrun`` first waits for every Wine process in the prefix, and the
game's fix has no business running for a helper. Stop's ``taskkill`` reuses the game's
command line, so it is put back to ``run`` there, or it would wait for the very game it is
asked to close.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends.launcher import NikkeBackend
from nadare.core import gamesandbox, protoncmd, sandbox, stopstate, umu

PROTON = "/runners/dw/proton"


# ---- protoncmd.as_game ---------------------------------------------------------------------


def test_a_direct_proton_run_becomes_waitforexitandrun():
    env = {"GAMEID": "umu-nikke"}
    argv = protoncmd.as_game([PROTON, "run", "game.exe", "-x"], env)
    assert argv == [PROTON, "waitforexitandrun", "game.exe", "-x"]


def test_no_game_id_uses_default_even_with_digits_in_prefix():
    env = {"STEAM_COMPAT_DATA_PATH": "/Games/Reverse 1999/prefix"}
    argv = protoncmd.as_game([PROTON, "run", "game.exe", "-x"], env)
    assert argv == [PROTON, "waitforexitandrun", "game.exe", "-x"]
    assert env["UMU_ID"] == "umu-default"


@pytest.mark.parametrize("env", [{"GAMEID": ""}, {"UMU_ID": "  "}, {"GAMEID": " ", "UMU_ID": ""}])
def test_a_blank_game_id_counts_as_none(env):
    argv = protoncmd.as_game([PROTON, "run", "game.exe"], env)
    assert argv == [PROTON, "waitforexitandrun", "game.exe"]
    assert env["UMU_ID"] == "umu-default"


def test_an_explicit_umu_id_alone_is_enough():
    env = {"UMU_ID": "umu-custom"}
    argv = protoncmd.as_game([PROTON, "run", "game.exe"], env)
    assert argv[1] == "waitforexitandrun"
    assert env["UMU_ID"] == "umu-custom"


def test_as_game_does_not_change_its_input():
    original = [PROTON, "run", "game.exe"]
    protoncmd.as_game(original, {"GAMEID": "0"})
    assert original == [PROTON, "run", "game.exe"]


@pytest.mark.parametrize(
    "argv",
    [
        ["/data/umu/umu-run", "game.exe"],  # umu chooses its own verb
        ["/usr/bin/wine", "game.exe"],  # plain Wine has no protonfixes
        [PROTON, "waitforexitandrun", "game.exe"],  # already right
        [PROTON, "runinprefix", "game.exe"],
        [],
    ],
)
def test_as_game_leaves_every_other_command_alone(argv):
    assert protoncmd.as_game(list(argv), {}) == argv


def test_the_game_id_reaches_protonfixes_as_umu_id():
    """umu turns GAMEID into UMU_ID; the direct path has to do it itself (CZN sets only GAMEID)."""
    env = {"GAMEID": "0"}
    protoncmd.as_game([PROTON, "run", "game.exe"], env)
    assert env["UMU_ID"] == "0"


def test_an_explicit_umu_id_wins():
    env = {"GAMEID": "umu-nikke", "UMU_ID": "umu-custom"}
    protoncmd.as_game([PROTON, "run", "game.exe"], env)
    assert env["UMU_ID"] == "umu-custom"


def test_no_game_id_defaults_umu_id():
    env: dict[str, str] = {}
    protoncmd.as_game([PROTON, "run", "game.exe"], env)
    assert env["UMU_ID"] == "umu-default"


def test_the_umu_path_gets_no_umu_id_from_here():
    """umu does the GAMEID -> UMU_ID step itself; Nadare must not second-guess it."""
    env = {"GAMEID": "0"}
    protoncmd.as_game(["/data/umu/umu-run", "game.exe"], env)
    assert "UMU_ID" not in env


@pytest.mark.parametrize("verb", ["run", "waitforexitandrun"])
def test_both_verbs_count_as_direct_proton_so_nadare_waits_for_wine(verb):
    assert protoncmd.is_direct_proton([PROTON, verb, "game.exe"])


def test_runinprefix_is_not_waited_for_as_a_direct_launch():
    assert not protoncmd.is_direct_proton([PROTON, "runinprefix", "game.exe"])


# ---- the real Play in the Flatpak's Sandbox ---------------------------------------------------


@pytest.fixture
def flatpak(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg-run"))
    (tmp_path / "xdg-run").mkdir()
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    monkeypatch.setattr(umu, "system", lambda *_a, **_k: None)
    monkeypatch.setattr(umu, "resolve", lambda *_a, **_k: "/managed/umu-run")


def _nikke(tmp_path: Path, monkeypatch, **profile) -> NikkeBackend:
    runner = tmp_path / "runner"
    write_exe(runner / "proton")
    write_exe(runner / "files" / "bin" / "wineserver")
    values = {"prefix": str(tmp_path / "prefix"), **profile}
    write_exe(tmp_path / "prefix" / "drive_c" / "NIKKE" / "Launcher" / "nikke_launcher.exe", "MZ")
    backend = NikkeBackend(make_context(tmp_path, "launcher-nikke", values))
    monkeypatch.setattr(backend, "resolve_runner", lambda: (runner, "proton"))
    return backend


def _inside(argv: list[str]) -> list[str]:
    return argv[argv.index("--", argv.index("flatpak-spawn")) + 1 :]


def test_sandboxed_play_starts_the_game_so_its_protonfixes_run(tmp_path, monkeypatch, flatpak):
    backend = _nikke(tmp_path, monkeypatch, secure_mode=True)
    argv, env, _target = backend.build_launch()
    proton = str(tmp_path / "runner" / "proton")
    inner = _inside(argv)
    at = inner.index(proton)
    assert inner[at + 1] == "waitforexitandrun"
    assert env["UMU_ID"] == env["GAMEID"]
    assert env["STEAM_COMPAT_DATA_PATH"]


def test_sandboxed_play_still_waits_for_wine_after_proton_returns(tmp_path, monkeypatch, flatpak):
    """waitforexitandrun waits for Wine BEFORE the game; a publisher launcher that starts the
    game and exits still needs the Sandbox's own wait afterwards (NTE, Strinova)."""
    argv, _env, _target = _nikke(tmp_path, monkeypatch, secure_mode=True).build_launch()
    assert "nadare-wait" in _inside(argv)


def test_a_sandboxed_helper_keeps_proton_run(tmp_path, monkeypatch, flatpak):
    backend = _nikke(tmp_path, monkeypatch, secure_mode=True)
    argv, _env = backend._prefix_command(["wineboot", "-u"], sandboxed=True)
    assert argv[:2] == [str(tmp_path / "runner" / "proton"), "run"]


def test_play_through_umu_is_unchanged(tmp_path, monkeypatch, flatpak):
    argv, _env, _target = _nikke(tmp_path, monkeypatch, secure_mode=False).build_launch()
    assert argv[0] == "/managed/umu-run"
    assert "waitforexitandrun" not in argv and "run" not in argv[:2]


# ---- Stop's taskkill ---------------------------------------------------------------------------


def test_stops_taskkill_runs_with_proton_run_not_the_games_verb(tmp_path, monkeypatch):
    backend = NikkeBackend(
        make_context(tmp_path, "launcher-nikke", {"prefix": str(tmp_path / "p")})
    )
    (tmp_path / "p").mkdir()
    monkeypatch.setattr(backend, "_stop_exe_names", lambda: ["nikke.exe"])
    inside = [PROTON, "waitforexitandrun", "nikke.exe"]
    backend._sandbox_wrapped = True
    backend._sandbox_inside = (list(inside), {"WINEPREFIX": "x"})
    backend._record_polite_stop(["bwrap", "--", *inside], {"WINEPREFIX": "x"}, 1)
    saved = stopstate.load(backend.prefix())
    assert saved is not None
    assert saved["commands"] == [[PROTON, "run", "taskkill", "/IM", "nikke.exe"]]


# ---- a game with no game id (Mongil) ----------------------------------------------------------


def test_sandboxed_mongil_uses_default_id(tmp_path, monkeypatch, flatpak):
    """Mongil has no umu id: its prefix path has no digit, so protonfixes would stop Proton."""
    from nadare.backends.direct import MongilBackend

    runner = tmp_path / "runner"
    write_exe(runner / "proton")
    write_exe(runner / "files" / "bin" / "wineserver")
    prefix = tmp_path / "Mongil Star Dive" / "prefix"
    backend = MongilBackend(make_context(tmp_path, "direct-mongil", {"prefix": str(prefix)}))
    monkeypatch.setattr(backend, "resolve_runner", lambda: (runner, "proton"))
    assert backend.umu_id is None
    argv, env = backend._prefix_command(["STARDIVE.exe"], sandboxed=True)
    argv = protoncmd.as_game(argv, env)
    at = argv.index(str(runner / "proton"))
    assert argv[at + 1] == "waitforexitandrun"
    assert env["UMU_ID"] == "umu-default"


@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("secure", [False, True])
def test_genshin_game_env_2472(tmp_path, monkeypatch, flatpak, packaged, secure):
    from nadare.backends.direct_games import GenshinBackend

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: packaged)
    monkeypatch.setattr(protoncmd, "refuse_if_userns_blocked", lambda: None)
    runner = tmp_path / "runner"
    write_exe(runner / "proton")
    backend = GenshinBackend(make_context(tmp_path, "direct-genshin"))
    monkeypatch.setattr(backend, "resolve_runner", lambda: (runner, "proton"))
    argv, env = backend._prefix_command(["GenshinImpact.exe"], sandboxed=secure)
    argv = protoncmd.as_game(argv, env)
    if packaged and secure:
        assert argv[1] == "waitforexitandrun"
        assert env["UMU_ID"] == "umu-default"
    else:
        assert argv[0] == "/managed/umu-run"
        assert "UMU_ID" not in env
