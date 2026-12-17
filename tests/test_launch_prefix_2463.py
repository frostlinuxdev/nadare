# SPDX-License-Identifier: GPL-3.0-or-later
"""The player's prefix goes around the Play command, outside the Sandbox."""

import contextlib
import threading
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import wine
from nadare.backends.direct import DirectBackend
from nadare.core import gamesandbox, process, protoncmd, sandbox, umu
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled


@pytest.mark.parametrize("packaged", [False, True], ids=["AppImage", "Flatpak"])
@pytest.mark.parametrize("secure", [False, True])
def test_play_wraps_the_complete_command(tmp_path, monkeypatch, packaged, secure):
    game = write_exe(tmp_path / "Game Folder" / "game.exe")
    runner = tmp_path / "runner"
    write_exe(runner / "proton")
    write_exe(runner / "files" / "bin" / "wineserver")
    wrapper = str(write_exe(tmp_path / "my wrapper"))
    profile = {
        "prefix": str(tmp_path / "prefix"),
        "install_dir": str(game.parent),
        "exe_name": game.name,
        "secure_mode": secure,
        "launch_args": '--name "two words"',
    }
    backend = DirectBackend(make_context(tmp_path, "direct", profile))
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: packaged)
    monkeypatch.setattr(umu, "system", lambda *a, **kw: None)
    monkeypatch.setattr(umu, "resolve", lambda *a, **kw: "/managed/umu-run")
    monkeypatch.setattr(umu, "note_first_runtime", lambda emit: None)
    monkeypatch.setattr(protoncmd, "refuse_if_userns_blocked", lambda: None)
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    monkeypatch.setattr(backend, "resolve_runner", lambda: (runner, "proton"))
    monkeypatch.setattr(backend, "_run_vcredist", lambda **kw: None)
    monkeypatch.setattr(backend, "_log_launch_details", lambda env: None)
    monkeypatch.setattr(backend, "_run_lock", contextlib.nullcontext)
    closed = threading.Event()
    closed.set()
    monkeypatch.setattr(backend, "_game_process_watch", lambda: contextlib.nullcontext(closed))
    if secure and not packaged:
        monkeypatch.setattr(backend, "_secure_wrap", lambda a, e: (["bwrap", "--", *a], e))
    stopped, started = [], []
    monkeypatch.setattr(backend, "_record_polite_stop", lambda a, *_: stopped.append(list(a)))
    monkeypatch.setattr(
        process, "run", lambda a, **kw: started.append(a) or SimpleNamespace(returncode=0)
    )
    for prefix, before, after in [
        ("", [], []),
        (f'"{wrapper}" --mode "high power"', [wrapper, "--mode", "high power"], []),
        (f'"{wrapper}" %command% "$HOME" ;', [wrapper], ["$HOME", ";"]),
    ]:
        backend.ctx.profile["launch_prefix"] = prefix
        assert backend._launch_direct() == 0
        original = stopped[-1]
        if secure:
            assert ("flatpak-spawn" if packaged else "bwrap") in original
        if secure and packaged:
            assert "waitforexitandrun" in original
            assert "--host" not in original
        else:
            assert "/managed/umu-run" in original
        assert original[-3:] == [str(game), "--name", "two words"]
        assert started[-1] == [*before, *original, *after]


@pytest.mark.parametrize("packaged", [True, False])
def test_missing_command_fails_at_play(tmp_path, monkeypatch, packaged):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: packaged)
    game = write_exe(tmp_path / "game.exe")
    profile = {
        "install_dir": str(tmp_path),
        "exe_name": game.name,
        "wine_binary": "/bin/wine",
        "launch_prefix": "missing-wrapper-2463 %command%",
    }
    backend = wine.WineBackend(make_context(tmp_path, "wine", profile))
    monkeypatch.setattr(backend, "_run_vcredist", lambda: None)
    monkeypatch.setattr(process, "run", lambda *a, **kw: pytest.fail("started a game"))
    with pytest.raises(BackendError, match="missing-wrapper-2463") as error:
        backend._launch()
    assert ("Flatpak" in str(error.value)) == packaged


def test_cancel_uses_wines_runner_even_with_a_prefix(tmp_path, monkeypatch):
    game = write_exe(tmp_path / "game.exe")
    wrapper = str(write_exe(tmp_path / "wrap"))
    profile = {
        "install_dir": str(tmp_path),
        "exe_name": game.name,
        "wine_binary": "/bin/wine",
        "launch_prefix": wrapper,
    }
    backend = wine.WineBackend(make_context(tmp_path, "wine", profile))
    monkeypatch.setattr(backend, "_run_vcredist", lambda: None)
    started, stopped = [], []

    def interrupt(cmd, **kwargs):
        started.append(cmd)
        raise Cancelled()

    monkeypatch.setattr(process, "run", interrupt)
    monkeypatch.setattr(wine, "_stop_wineserver", lambda cmd, env: stopped.append(cmd))
    with pytest.raises(Cancelled):
        backend._launch()
    assert stopped == [["/bin/wine", str(game)]]
    assert started == [[wrapper, *stopped[0]]]


def test_relative_wrapper_stays_the_executable_checked_before_changing_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    wrapper = write_exe(tmp_path / "wrapper")
    game = tmp_path / "game"
    game.mkdir()
    write_exe(game / "wrapper")
    seen = []
    monkeypatch.setattr(
        process, "run", lambda a, **kw: seen.append(a) or SimpleNamespace(returncode=0)
    )
    wine.stream(["wine", "game.exe"], {}, cwd=game, launch_prefix="./wrapper")
    assert seen == [[str(wrapper), "wine", "game.exe"]]
