# SPDX-License-Identifier: GPL-3.0-or-later
"""A Move or import to another disk that is killed leaves no copy behind (#2650, #2651)."""

from __future__ import annotations

import os

import pytest

from nadare.core import folderproof, importmove, libraries, relocate
from nadare.core.config import Config

MARK = ".nadare-proof-import"


class Killed(BaseException):
    pass


@pytest.fixture(autouse=True)
def _cross_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(relocate, "_same_device", lambda src, dst: False)
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))


def _game(tmp_path):
    install, prefix = tmp_path / "old" / "Game", tmp_path / "old" / "prefix"
    install.mkdir(parents=True)
    (install / "game.pak").write_bytes(b"pak")
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "system.reg").write_text("reg", encoding="utf-8")
    config = Config.load(tmp_path / "config.json")
    config.add_profile(
        "g", backend="direct-wuwa", title="Game", install_dir=str(install), prefix=str(prefix)
    )
    config.save()
    library = tmp_path / "Games"
    library.mkdir()
    return config, library, install, prefix


def _start(config):
    fresh = Config.load(config.path)
    with fresh.locked():
        if libraries.backfill(fresh):
            fresh.save()
    importmove.forget_if_recorded(fresh)
    return Config.load(config.path)


def _kill_import(monkeypatch, config, library, where):
    """Run the import and stop it dead: no clean-up code of the run gets to work."""
    move = importmove.plan(config, "g", library)
    with monkeypatch.context() as m:
        m.setattr(relocate, "_remove_partial", lambda partial: None)
        m.setattr(importmove, "_clear_journal", lambda move: None)
        m.setattr(importmove, "_undo", lambda *a: True)
        if where == "copying":

            def copy(src, partial, *_a):
                (partial / "half.bin").write_bytes(b"half")
                raise Killed

            m.setattr(relocate, "_copy", copy)
        elif where == "before the record":
            real = importmove._write_journal

            def write(move, copies=None, *, claim=False):
                if copies:
                    raise Killed
                real(move, copies, claim=claim)

            m.setattr(importmove, "_write_journal", write)
        else:
            real_rename = os.rename

            def rename(src, dst, **kwargs):
                real_rename(src, dst, **kwargs)
                if str(src).endswith(relocate.PARTIAL_SUFFIX):
                    raise Killed

            m.setattr(os, "rename", rename)
        with pytest.raises(Killed):
            importmove.run(move)
    return move


@pytest.mark.parametrize("where", ["copying", "before the record", "just renamed"])
def test_a_killed_import_leaves_nothing_and_can_be_retried(tmp_path, monkeypatch, where):
    config, library, install, prefix = _game(tmp_path)
    move = _kill_import(monkeypatch, config, library, where)
    assert move.journal.exists()
    assert any(move.home.iterdir())

    after = _start(config)

    assert not move.journal.exists()
    assert not move.home.exists()
    assert after.profiles["g"]["install_dir"] == str(install)
    assert (install / "game.pak").is_file() and (prefix / "system.reg").is_file()
    again = importmove.plan(after, "g", library)
    assert again.home == move.home
    importmove.run(again)
    assert (again.home / "install" / "game.pak").read_bytes() == b"pak"


def test_a_retry_in_the_same_window_takes_over_from_the_killed_run(tmp_path, monkeypatch):
    config, library, _install, _prefix = _game(tmp_path)
    _kill_import(monkeypatch, config, library, "copying")

    again = importmove.plan(config, "g", library)
    importmove.run(again)

    assert (again.home / "install" / "game.pak").read_bytes() == b"pak"
    assert not (again.home / "install" / "half.bin").exists()


@pytest.mark.parametrize("change", ["other mark", "no mark", "original replaced"])
def test_an_unfinished_copy_without_proof_is_kept(tmp_path, monkeypatch, change):
    config, library, install, _prefix = _game(tmp_path)
    move = _kill_import(monkeypatch, config, library, "copying")
    partial = move.home / "install.nadare-partial"
    if change == "other mark":
        folderproof.stamp(partial, "import")
    elif change == "no mark":
        (partial / MARK).unlink()
    else:
        folderproof.stamp(install, "import")

    _start(config)

    assert (partial / "half.bin").read_bytes() == b"half"
    assert (install / "game.pak").is_file()


def _finished_copy(tmp_path):
    """A plain Move stopped after the copy got its name, before the game was pointed at it."""
    config, library, _install, prefix = _game(tmp_path)
    target = library / "px"
    profile = config.profiles["g"]
    relocate.begin_move(profile, prefix, target)
    config.save()
    relocate.move_tree(
        prefix, target, journal=config.profiles["g"][relocate.MOVE_IN_PROGRESS],
        checkpoint=config.save,
    )
    return config, prefix, target


def test_a_finished_copy_the_game_never_used_is_removed(tmp_path):
    config, prefix, target = _finished_copy(tmp_path)
    assert (target / "system.reg").is_file()

    after = _start(config)

    assert not target.exists()
    assert (prefix / "system.reg").is_file()
    assert relocate.MOVE_IN_PROGRESS not in after.profiles["g"]


@pytest.mark.parametrize("mark", [".nadare-proof-{}", ".nadare-proof-{}.0123abcd.tmp"])
def test_marks_made_while_the_game_was_being_pointed_at_the_copy_do_not_keep_it(tmp_path, mark):
    """Pointing the game at the copy marks the copy first, then saves the settings."""
    config, prefix, target = _finished_copy(tmp_path)
    for name in folderproof.MARKER_NAMES:
        role = name.removeprefix(".nadare-proof-")
        if role != "move":
            (target / mark.format(role)).write_text("0" * 32 + "\n", encoding="ascii")

    _start(config)

    assert not target.exists()
    assert (prefix / "system.reg").is_file()


@pytest.mark.parametrize("use", ["this game", "another game", "no proof"])
def test_a_finished_copy_in_use_or_without_proof_is_kept(tmp_path, use):
    config, prefix, target = _finished_copy(tmp_path)
    if use == "this game":
        config.profiles["g"]["prefix"] = str(target)
    elif use == "another game":
        config.add_profile("h", backend="direct-wuwa", title="H", prefix=str(target))
    else:
        folderproof.stamp(target, "move")
    config.save()

    _start(config)

    assert (target / "system.reg").is_file()
    assert (prefix / "system.reg").is_file()


@pytest.mark.parametrize(
    "change", ["new file", "edited file", "new link", "original lost a file", "original edited"]
)
def test_a_finished_copy_that_differs_from_the_original_is_kept(tmp_path, change):
    config, prefix, target = _finished_copy(tmp_path)
    if change == "new file":
        (target / "drive_c" / "save.dat").write_bytes(b"progress")
    elif change == "edited file":
        (target / "system.reg").write_text("changed", encoding="utf-8")
    elif change == "new link":
        (target / "drive_c" / "saves").symlink_to(tmp_path)
    elif change == "original lost a file":
        (prefix / "system.reg").unlink()
    else:
        os.utime(prefix / "system.reg", (1, 1))
    before = sorted(p.relative_to(target) for p in target.rglob("*"))

    after = _start(config)

    assert sorted(p.relative_to(target) for p in target.rglob("*")) == before
    assert relocate.MOVE_IN_PROGRESS not in after.profiles["g"]
    assert after.profiles["g"]["prefix"] == str(prefix)


def test_forgetting_a_move_that_never_started_is_saved(tmp_path):
    config, library, _install, prefix = _game(tmp_path)
    relocate.begin_move(config.profiles["g"], prefix, library / "px")
    config.save()

    after = _start(config)

    assert relocate.MOVE_IN_PROGRESS not in after.profiles["g"]


def _moved_with_original_left(tmp_path):
    """A committed Move to another disk whose original still has to go."""
    config, library, _install, prefix = _game(tmp_path)
    for number in range(4):
        (prefix / "drive_c" / f"f{number}.dll").write_bytes(b"dll%d" % number)
    target = library / "px"
    relocate.move_tree(prefix, target)
    profile = config.profiles["g"]
    profile.update(relocate.with_pending_original({}, profile, prefix, target))
    profile["prefix"] = str(target)
    config.save()
    return config, prefix, target


def _finish_originals(config):
    for name, old, new in relocate.pending_originals(config):
        relocate.remove_original(old, new, recheck=True)
        relocate.forget_pending_original(config.profiles[name], old)


@pytest.mark.parametrize("after", [1, 2, 4])
def test_deleting_the_original_goes_on_after_it_was_killed(tmp_path, monkeypatch, after):
    config, prefix, target = _moved_with_original_left(tmp_path)
    real, count = os.unlink, 0

    def unlink(path, **kwargs):
        nonlocal count
        if count == after:
            raise Killed
        count += 1
        real(path, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "unlink", unlink)
        with pytest.raises(Killed):
            relocate.remove_original(prefix, target)
    assert prefix.is_dir()

    _finish_originals(Config.load(config.path))

    assert not prefix.exists()
    assert (target / "system.reg").read_text(encoding="utf-8") == "reg"
    assert len(list((target / "drive_c").iterdir())) == 4


@pytest.mark.parametrize("change", ["only in the original", "different bytes", "link"])
def test_what_is_left_of_the_original_stays_when_the_copy_lacks_it(tmp_path, change):
    config, prefix, target = _moved_with_original_left(tmp_path)
    (prefix / "drive_c" / "f0.dll").unlink()
    if change == "only in the original":
        (prefix / "drive_c" / "save.dat").write_bytes(b"mine")
    elif change == "different bytes":
        same = os.stat(target / "drive_c" / "f1.dll")
        (target / "drive_c" / "f1.dll").write_bytes(b"\0\0\0\0")
        os.utime(target / "drive_c" / "f1.dll", ns=(same.st_atime_ns, same.st_mtime_ns))
    else:
        (prefix / "saves").symlink_to("drive_c")
    before = sorted(prefix.rglob("*"))

    _finish_originals(Config.load(config.path))

    assert sorted(prefix.rglob("*")) == before


def test_a_file_missing_from_the_fresh_copy_keeps_the_original(tmp_path):
    """Right after a Move nothing may be missing on either side."""
    _config, prefix, target = _moved_with_original_left(tmp_path)
    (prefix / "drive_c" / "f0.dll").unlink()
    assert not relocate.remove_original(prefix, target).removed
    assert (prefix / "system.reg").is_file()


def test_a_folder_with_very_many_subfolders_is_deleted(tmp_path):
    import resource

    from nadare.core import removal

    wide = tmp_path / "wide"
    for number in range(600):
        (wide / str(number) / "sub").mkdir(parents=True)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (400, hard))
    try:
        with removal.pinned_tree(wide) as tree:
            outcome = tree.delete()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert not outcome.leftovers
    assert not wide.exists()
