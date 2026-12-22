# SPDX-License-Identifier: GPL-3.0-or-later
"""#2596: recovery and preflight checks look at the whole situation before they act."""

from __future__ import annotations

import json

import pytest

from nadare import app
from nadare.core import (
    flatpakmove,
    folderproof,
    installlock,
    pairedmove,
    patches,
    paths,
    pending,
    prefixmove,
    relink,
    relocate,
    removal,
    uninstall_all,
)
from nadare.core.config import Config


@pytest.fixture
def places(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.setenv("HOME", str(home))
    return home


def _interrupted(home):
    old_conf = paths.config_dir()
    new_data, new_conf = flatpakmove.targets(home)
    old_conf.mkdir(parents=True)
    (old_conf / "config.json").write_text(json.dumps({"profiles": {}, "active_profile": ""}))
    new_data.mkdir(parents=True)
    (old_conf / flatpakmove.JOURNAL).write_text(json.dumps({
        "data_from": str(paths.data_dir()), "data_to": str(new_data),
        "config_from": str(old_conf), "config_to": str(new_conf),
    }))
    return old_conf / flatpakmove.JOURNAL, new_conf / "config.json"


def test_the_next_start_finishes_a_move_to_the_flatpak(places):
    journal, config = _interrupted(places)
    assert app.run_cli(["list"]) == 0
    assert not journal.exists()
    assert config.is_file()


def test_a_data_folder_with_a_file_in_it_is_still_a_conflict(places):
    journal, config = _interrupted(places)
    (paths.data_dir() / "profiles").mkdir(parents=True)
    (paths.data_dir() / "profiles" / "save").write_text("x")
    assert "nothing was changed" in flatpakmove.finish_interrupted()[0]
    assert journal.exists() and not config.exists()


def test_removing_everything_stops_first_when_one_drive_is_missing(places, tmp_path, monkeypatch):
    monkeypatch.setattr(removal, "_running_problem", lambda config, name: None)
    config = Config.load(paths.config_file())
    data = paths.profiles_dir() / "first"
    data.mkdir(parents=True)
    (data / "save.dat").write_text("x")
    config.add_profile("first", backend="wine", title="First")
    missing = str(tmp_path / "unplugged" / "game")
    config.add_profile("second", backend="wine", title="Second", install_dir=missing,
                       installed_paths={"install_dir": missing})
    config.save()
    report = uninstall_all.run(
        config, applications_dir=tmp_path / "apps", desktop_dir=tmp_path / "desk"
    )
    assert report.refused
    assert (data / "save.dat").exists()


def test_recovery_reads_the_journal_under_the_lock(tmp_path, monkeypatch):
    journal = patches._journal_path(tmp_path)
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({"patch": "p", "files": [{"dest": "x"}]}))
    hold = installlock.hold

    def finished_meanwhile(*args, **kwargs):
        journal.unlink()  # the other window completed its patch while this one waited
        return hold(*args, **kwargs)

    monkeypatch.setattr(installlock, "hold", finished_meanwhile)
    monkeypatch.setattr(
        patches, "_undo_entries", lambda *a: pytest.fail("undid a finished patch")
    )
    assert patches.recover(tmp_path) == []


def test_a_prefix_holding_only_our_marker_can_be_rebuilt(tmp_path):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    assert folderproof.try_stamp(prefix, "rebuild") is not None
    assert prefixmove.move_aside(prefix).is_dir()
    prefix.mkdir()
    folderproof.try_stamp(prefix, "rebuild")
    (prefix / "letter.txt").write_text("x")
    with pytest.raises(prefixmove.PrefixMoveError):
        prefixmove.move_aside(prefix)


@pytest.mark.parametrize("extra", [(), (1, 2), (1, 2, "t"), (1, 2, "t", {})])
def test_every_move_record_the_move_writes_is_understood(extra):
    (found,) = pending._originals("game", [["/old", "/new", *extra]])
    assert "damaged" not in found.detail
    assert ("never deleted" in found.detail) is (len(extra) < 3)


def test_a_paired_move_refuses_one_new_folder_inside_the_other_old_one(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    home = tmp_path / "old" / "Nadare" / "Silver Palace"
    install, prefix = home / "install", home / "prefix"
    install.mkdir(parents=True)
    (install / "game.exe").write_bytes(b"game")
    (prefix / "drive_c").mkdir(parents=True)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile(
        "silverpalace",
        backend="direct-silverpalace",
        title="Silver Palace",
        install_dir=str(install),
        prefix=str(prefix),
        owned_trees=["install_dir", "prefix"],
        owned_paths={
            "install_dir": str(install.resolve()),
            "prefix": str(prefix.resolve()),
        },
        owned_dirs=[str(home)],
    )
    cfg.save()
    bad_lib = prefix / "sub"
    bad_lib.mkdir()
    good_lib = tmp_path / "linux"
    good_lib.mkdir()
    monkeypatch.setattr(relocate, "_same_device", lambda s, d: True)
    with pytest.raises(relink.RelinkError):
        pairedmove.plan(
            cfg, "silverpalace",
            install_library=bad_lib, prefix_library=good_lib,
        )
