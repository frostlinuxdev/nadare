# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A plain Wine in the home folder works in the Sandbox.

It finds its own libraries (#2726), and the Sandbox waits until it is done (#2727).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends.wine import WineBackend
from nadare.core import gamesandbox
from nadare.core.backends import BackendError


def _wine(root: Path) -> Path:
    for name in ("bin/wine", "bin/wineserver", "bin/other-tool", "lib/wine/ntdll.so"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text('#!/bin/sh\nexec sh -c "$1"\n')
        (root / name).chmod(0o755)
    (root / "share/wine").mkdir(parents=True)
    (root / "share/wine/wine.inf").write_text("inf")
    (root / "share/secret.txt").write_text("secret")
    return root / "bin/wine"


def _home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    prefix = home / "prefix"
    prefix.mkdir(parents=True)
    return home, prefix


@pytest.mark.parametrize("linked", [False, True])
def test_wine_sees_its_own_files_and_nothing_beside_them(tmp_path, linked):
    if not shutil.which("bwrap") or not gamesandbox.works()[0]:
        pytest.skip("bubblewrap does not run here")
    home, prefix = _home(tmp_path)
    root = home / ".local"
    wine = _wine(root)
    if linked:
        (home / "wine").symlink_to(wine)
        wine = home / "wine"
    names = ("bin/wineserver", "lib/wine/ntdll.so", "share/wine/wine.inf")
    hidden = ("bin/other-tool", "share/secret.txt")
    script = "; ".join(f"test -e {root / n} && echo {n}" for n in (*names, *hidden))
    script += f"; echo x >> {root}/lib/wine/ntdll.so || echo read-only"
    argv, env = gamesandbox.wrap(
        [str(wine), script], {"PATH": "/usr/bin:/bin"}, prefix=prefix, home=home
    )
    done = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert done.stdout.split() == [*names, "read-only"], done.stderr


def test_the_flatpak_sandbox_shows_them_too(tmp_path):
    home, prefix = _home(tmp_path)
    root = home / "wine-10"
    wine = _wine(root)
    argv, _env = gamesandbox.wrap_flatpak(
        [str(wine), "game.exe"], {}, prefix=prefix, home=home, env_dir=str(tmp_path)
    )
    for name in ("bin/wine", "bin/wineserver", "lib", "share/wine"):
        assert f"--sandbox-expose-path-ro={root / name}" in argv


def test_a_program_that_is_not_wine_brings_nothing_else(tmp_path):
    home, _prefix = _home(tmp_path)
    wine = _wine(home / "wine-10")
    assert gamesandbox.wine_files(wine.with_name("other-tool")) == []
    shutil.rmtree(home / "wine-10/lib")
    assert gamesandbox.wine_files(wine) == []


@pytest.mark.parametrize("overlay", [False, True])
def test_the_sandbox_stays_until_wine_has_saved_its_registry(tmp_path, overlay):
    """The Sandbox ends every process in it, so it may not close when ``wine`` returns."""
    if not shutil.which("bwrap") or not gamesandbox.works()[0]:
        pytest.skip("bubblewrap does not run here")
    home, prefix = _home(tmp_path)
    wine = _wine(home / "wine-10")
    saved = prefix / "system.reg"
    # As Wine: the server goes on after the program, and `wineserver -w` returns once it is done.
    wine.write_text(f'#!/bin/sh\n(sleep 1; echo saved > {saved}) >/dev/null 2>&1 &\nexit 7\n')
    wine.with_name("wineserver").write_text(
        f'#!/bin/sh\n[ "$1" = -w ] && [ "$WINEPREFIX" = {prefix} ] || exit 9\n'
        f"while [ ! -e {saved} ]; do sleep 0.1; done\n"
    )
    argv = [str(wine), "game.exe"]
    if overlay:
        mangohud = home / "mangohud"
        mangohud.write_text('#!/bin/sh\nexec "$@"\n')
        mangohud.chmod(0o755)
        argv.insert(0, str(mangohud))
    env = {"PATH": "/usr/bin:/bin", "WINEPREFIX": str(prefix)}
    argv, env = gamesandbox.wrap(argv, env, prefix=prefix, home=home)
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 7, done.stderr
    assert saved.read_text() == "saved\n"


def _backend(tmp_path: Path, wine: Path, **extra) -> WineBackend:
    write_exe(tmp_path / "game/game.exe", "MZ")
    profile = {
        "install_dir": str(tmp_path / "game"),
        "exe_name": "game.exe",
        "wine_binary": str(wine),
        "secure_mode": True,
        **extra,
    }
    return WineBackend(make_context(tmp_path, "wine", profile))


@pytest.mark.parametrize("custom", [True, False])
def test_a_new_prefix_exists_before_the_sandbox_starts(tmp_path, custom):
    """The Sandbox opens only existing folders; one Wine makes inside it is lost at exit."""
    extra = {"prefix": str(tmp_path / "games-prefix")} if custom else {}
    backend = _backend(tmp_path, _wine(tmp_path / "wine-10"), **extra)
    prefix = backend._prefix()
    assert not prefix.exists()
    backend._prefix_command(["game.exe"], sandboxed=True)
    assert prefix.is_dir()


def test_what_the_first_start_writes_to_a_new_prefix_is_kept(tmp_path):
    if not shutil.which("bwrap") or not gamesandbox.works()[0]:
        pytest.skip("bubblewrap does not run here")
    prefix = tmp_path / "games-prefix"
    wine = _wine(tmp_path / "wine-10")
    wine.write_text('#!/bin/sh\nmkdir -p "$WINEPREFIX" && echo saved > "$WINEPREFIX/user.reg"\n')
    argv, env, _prefix, _target = _backend(tmp_path, wine, prefix=str(prefix)).build()
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert (prefix / "user.reg").is_file(), done.stderr
    assert (prefix / "user.reg").read_text() == "saved\n"


def test_without_the_sandbox_wine_still_makes_its_own_prefix(tmp_path):
    prefix = tmp_path / "games-prefix"
    backend = _backend(tmp_path, _wine(tmp_path / "wine-10"), prefix=str(prefix))
    backend._prefix_command(["game.exe"], sandboxed=False)
    assert not prefix.exists()


def test_a_prefix_on_a_missing_folder_is_refused_not_lost(tmp_path):
    prefix = tmp_path / "unplugged/prefix"
    backend = _backend(tmp_path, _wine(tmp_path / "wine-10"), prefix=str(prefix))
    with pytest.raises(BackendError, match="unplugged"):
        backend._prefix_command(["game.exe"], sandboxed=True)
    assert not prefix.parent.exists()
