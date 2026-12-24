# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A sandboxed game writes its own shader cache, not another game's and not the shared locales.

Each game's shader caches and the locales Nadare compiled for the Steam Runtime are also loaded by
games that run outside the Sandbox.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from nadare.core import gamesandbox, paths, pvlocales, shadercache

PROBE = r"""
for f in "$OWN/mine" "$OTHER/planted" "$LOCALES/planted" "$XDG_CACHE_HOME/free"; do
  (echo x > "$f") 2>/dev/null
done
mv "$SHADERS" "$SHADERS.away" 2>/dev/null
mv "$LOCALES" "$LOCALES.away" 2>/dev/null
mkdir -p "$OTHER" "$LOCALES" 2>/dev/null
cat "$LOCALES/kept" "$OWN/old"
"""


@pytest.fixture
def home(monkeypatch):
    disk = "/var/tmp" if os.access("/var/tmp", os.W_OK) else None
    with tempfile.TemporaryDirectory(prefix="nadare-cache-", dir=disk) as folder:
        home = Path(folder).resolve() / "home"
        (home / "Games/g/prefix").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        for key, name in (("CACHE", ".cache"), ("STATE", ".local/state"), ("DATA", ".local/share")):
            monkeypatch.setenv(f"XDG_{key}_HOME", str(home / name))
        yield home


def _env(home: Path, profile: str) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
    }
    shadercache.prepare(profile, env, lambda _line: None)
    return env


def _wrap(home: Path, env: dict[str, str], argv: list[str] | None = None, bwrap: str = "bwrap"):
    return gamesandbox.wrap(
        argv or ["/bin/true"], env, prefix=home / "Games/g/prefix", home=home, bwrap=bwrap
    )


def _run(home: Path, env: dict[str, str]) -> str:
    bwrap = gamesandbox.shutil.which(gamesandbox.BINARY)
    if bwrap is None or not gamesandbox.works(bwrap)[0]:
        pytest.skip("working system bwrap not available here")
    argv, wrapped = _wrap(home, env, ["/bin/sh", "-c", PROBE], bwrap)
    done = subprocess.run(
        argv, env=wrapped, capture_output=True, text=True, timeout=15, check=False
    )
    return done.stdout + done.stderr


def test_a_sandboxed_game_cannot_write_what_other_games_load(home):
    _env(home, "other")
    env = _env(home, "mine")
    locales = paths.cache_dir() / pvlocales.FOLDER
    locales.mkdir()
    (locales / "kept").write_text("locale file\n")
    own, other = shadercache.mesa_dir("mine"), shadercache.mesa_dir("other")
    (own / "old").write_text("shader\n")
    env |= {
        "OWN": str(own),
        "OTHER": str(other),
        "LOCALES": str(locales),
        "SHADERS": str(paths.shader_cache_dir()),
    }
    out = _run(home, env)
    assert "locale file" in out and "shader" in out  # both stay readable
    assert (own / "mine").is_file()
    assert (paths.cache_dir() / "sandbox-cache/free").is_file()
    assert list(other.iterdir()) == []
    assert [p.name for p in locales.iterdir()] == ["kept"]


def test_a_game_cannot_make_the_folders_first(home):
    env = _env(home, "mine")
    locales = paths.cache_dir() / pvlocales.FOLDER
    env |= {
        "OWN": str(shadercache.mesa_dir("mine")),
        "OTHER": str(shadercache.mesa_dir("other")),
        "LOCALES": str(locales),
        "SHADERS": str(paths.shader_cache_dir()),
    }
    _run(home, env)
    assert not locales.exists()
    assert not shadercache.mesa_dir("other").exists()


def test_a_linked_cache_keeps_the_same_rules(home):
    """The second view, at the path as written, must not show the whole folder writable."""
    real = home.parent / "disk"
    real.mkdir()
    (home / ".cache").symlink_to(real)
    test_a_sandboxed_game_cannot_write_what_other_games_load(home)


def test_links_left_in_the_cache_are_not_followed(home):
    """An earlier version let a game plant links; the folders they point to stay hidden."""
    env = _env(home, "mine")
    private = home / "private"
    private.mkdir()
    own = shadercache.mesa_dir("mine")
    own.rmdir()
    own.symlink_to(private)
    argv, _wrapped = _wrap(home, env)
    assert str(private) not in argv

    shared = paths.shader_cache_dir()
    shared.rename(home / "away")
    shared.symlink_to(private)
    argv, _wrapped = _wrap(home, env)
    assert str(private) not in argv
    assert private.is_dir()
    assert shared.is_dir() and not shared.is_symlink()


def test_the_flatpak_gets_only_the_folders_the_game_may_write(home):
    """Flatpak mounts every read-only folder after the writable ones, whatever their order here
    (measured, 1.16.6 and 1.18.6): a read-only folder above a writable one makes it read-only."""
    env = _env(home, "mine")
    _env(home, "other")
    cache = paths.cache_dir() / "sandbox-cache"
    private = home / "private"
    private.mkdir()
    (cache / "umu").mkdir()
    (cache / "planted").symlink_to(private)
    files = home / "env"
    files.mkdir()
    argv, _wrapped = gamesandbox.wrap_flatpak(
        ["true"], env, prefix=home / "Games/g/prefix", home=home, env_dir=files
    )
    shared = paths.shader_cache_dir()
    writable = [a.partition("=")[2] for a in argv if a.startswith("--sandbox-expose-path=")]
    read_only = [a.partition("=")[2] for a in argv if a.startswith("--sandbox-expose-path-ro=")]
    assert not [(w, r) for w in writable for r in read_only if Path(w).is_relative_to(r)]
    assert str(cache) not in writable and str(private) not in writable
    names = ("fontconfig", "nvidia", "protonfixes", "umu")
    assert {str(cache / name) for name in names} <= set(writable)
    assert sorted(p for p in writable if Path(p).is_relative_to(shared)) == [
        str(shared / "games/mine" / layer) for layer in ("mesa", "nvidia", "vkd3d")
    ]
