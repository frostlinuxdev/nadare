# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A cut-off Uninstall must not leave a game that still looks installed.

A game counts as installed while its program is on disk. The folder was deleted in the order the
disk listed it, so a crash could take the game's data and leave the program: the page offered Play
for half a game, and the "Uninstall did not finish" notice stayed away because it only shows for a
game that is not installed. The program now goes first.
"""

from __future__ import annotations

import shutil

import pytest

from nadare.core import backends, pending, removal
from nadare.core.config import Config


class PowerCut(BaseException):
    """Stands for the process being killed: nothing in the code under test may catch it."""


def _game(tmp_path, monkeypatch, backend, exe, **extra):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setattr(removal, "_running_problem", lambda *_a, **_k: None)
    install = tmp_path / "games" / "g"
    program = install / exe
    program.parent.mkdir(parents=True)
    program.write_text("x")
    (install / "data.pak").write_text("x")
    cfg = Config(tmp_path / "config.json", {"version": 1, "profiles": {}})
    cfg.add_profile(
        "g", backend=backend, title="G", install_dir=str(install),
        prefix=str(tmp_path / "prefix"), owned_trees=["install_dir"], **extra,
    )
    cfg.save()
    return cfg, install, program


def _cut_off_at_first_delete(monkeypatch):
    def killed(*_args, **_kwargs):
        raise PowerCut

    monkeypatch.setattr(shutil, "rmtree", killed)


def _state(cfg):
    return backends.create("g", cfg).status().state


@pytest.mark.parametrize("backend", ["direct-dna", "direct-strinova"])
def test_a_cut_off_uninstall_reads_not_installed_and_is_named(tmp_path, monkeypatch, backend):
    exe = backends.get(backend).direct_exe
    cfg, install, program = _game(tmp_path, monkeypatch, backend, exe, install_mode="direct")
    assert _state(cfg) == "installed"
    _cut_off_at_first_delete(monkeypatch)
    with pytest.raises(PowerCut):
        removal.remove_game(cfg, "g", delete_trees=["install_dir"])
    assert (install / "data.pak").exists()  # the rest is still there
    assert not program.exists()
    assert _state(cfg) == "not_installed"
    assert pending.removal_leftovers(cfg.profiles["g"]) == [str(install)]


def test_a_refused_delete_keeps_the_program(tmp_path, monkeypatch):
    exe = backends.get("direct-dna").direct_exe
    cfg, _install, program = _game(tmp_path, monkeypatch, "direct-dna", exe, install_mode="direct")
    monkeypatch.setattr(removal, "_mountinfo_points", lambda: None)  # cannot tell mounts
    removal.remove_game(cfg, "g", delete_trees=["install_dir"])
    assert program.exists()


def _tree(tmp_path):
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "game.exe").write_text("x")
    return root


def test_only_a_program_inside_the_deleted_folder_goes(tmp_path):
    root = _tree(tmp_path)
    outside = tmp_path / "other" / "game.exe"
    outside.parent.mkdir()
    outside.write_text("mine")
    (root / "link").symlink_to(outside.parent)
    wanted = [outside, root / "link" / "game.exe", root / ".." / "other" / "game.exe"]
    removal._rmtree_safely(root, first=wanted)
    assert not root.exists()
    assert outside.read_text() == "mine"


def test_a_program_in_a_kept_folder_stays(tmp_path):
    root = _tree(tmp_path)
    program = root / "bin" / "game.exe"
    removal._rmtree_safely(root, keep=[root / "bin"], first=[program])
    assert program.exists()


def test_a_program_on_another_drive_stays(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    program = root / "bin" / "game.exe"
    real = removal._is_mount
    monkeypatch.setattr(
        removal, "_is_mount", lambda path, mounts: path.name == "bin" or real(path, mounts)
    )
    monkeypatch.setattr(removal, "_has_mount_below", lambda *_a: True)
    outcome = removal._rmtree_safely(root, first=[program])
    assert program.exists()
    assert outcome.mounts == [root / "bin"]


def test_a_cut_off_uninstall_of_a_game_inside_its_prefix_reads_not_installed(
    tmp_path, monkeypatch
):
    cfg, _install, _program = _game(tmp_path, monkeypatch, "stove-czn", "unused.exe")
    cfg.profiles["g"].pop("install_dir")
    cfg.profiles["g"]["owned_trees"] = ["prefix"]
    cfg.save()
    shield = backends.create("g", cfg).shield()
    shield.parent.mkdir(parents=True)
    shield.write_text("x")
    assert _state(cfg) == "installed"
    _cut_off_at_first_delete(monkeypatch)
    with pytest.raises(PowerCut):
        removal.remove_game(cfg, "g", delete_trees=["prefix"])
    assert not shield.exists()
    assert _state(cfg) == "not_installed"
