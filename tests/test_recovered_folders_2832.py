# SPDX-License-Identifier: GPL-3.0-or-later
"""#2832: after damaged settings, the folders of games are never offered as removed games.

Only the start that recovers the settings has a notice. The next start loads a valid file
with no games in it, so the copy the recovery kept has to count as well.
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from runner_layout import make_runner

from nadare.core import paths, profilefolders, runners
from nadare.core.config import Config
from nadare.gui.disk_space_panel import DiskSpacePanel, ProfileFoldersDialog


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def game(tmp_path, monkeypatch):
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: tmp_path / "runners")
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    folder = paths.profiles_dir() / "czn"
    (folder / "prefix").mkdir(parents=True)
    (folder / "prefix" / "save.dat").write_bytes(b"s" * 100)
    return folder


def _wait(qapp, predicate, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _second_start(file) -> Config:
    """Damaged settings, one start that recovers them and saves, then the next start."""
    file.write_text("{ damaged")
    first = Config.load(file)
    assert first.notice
    first.save()
    second = Config.load(file)
    assert not second.notice and not second.profiles
    return second


def test_the_start_after_a_recovery_offers_no_folder(qapp, tmp_path, game):
    config = _second_start(tmp_path / "config.json")
    panel = DiskSpacePanel()
    try:
        panel.load(config)
        panel.refresh()
        assert _wait(qapp, lambda: panel.runners_found is not None)
        assert not panel.folders_found
        assert not panel.review_button.isEnabled()
        copy = profilefolders.recovered_copy(config.path)
        assert copy is not None and copy in panel.folders_label.text()
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("kind", ["corrupt", "library"])
def test_either_kind_of_copy_marks_the_state(tmp_path, kind):
    file = tmp_path / "config.json"
    file.write_text("{}")
    assert profilefolders.recovered_copy(file) is None
    copy = tmp_path / f"config.json.{kind}-20261223"
    copy.write_text("{}")
    assert profilefolders.recovered_copy(file) == copy.name


def test_a_symlinked_settings_file_is_checked_where_it_really_is(tmp_path):
    real = tmp_path / "dotfiles" / "nadare.json"
    real.parent.mkdir()
    link = tmp_path / "config.json"
    real.write_text("{}")
    link.symlink_to(real)
    config = _second_start(link)
    assert profilefolders.recovered_copy(config.path)


def test_an_open_review_deletes_nothing_once_the_settings_were_recovered(qapp, tmp_path, game):
    file = tmp_path / "config.json"
    config = Config.load(file)
    dialog = ProfileFoldersDialog(config, profilefolders.find({}, []))
    try:
        file.with_name("config.json.corrupt-20261222-101010-abcdef01").write_text("{ damaged")
        dialog._delete(list(dialog._folders), {}, [])
        assert (game / "prefix" / "save.dat").is_file()
    finally:
        dialog.deleteLater()


def test_without_a_recovery_a_removed_game_is_still_offered_and_deleted(qapp, tmp_path, game):
    config = Config.load(tmp_path / "config.json")
    config.save()
    assert profilefolders.recovered_copy(config.path) is None
    folders = profilefolders.find(config.profiles, [])
    assert [f.path.name for f in folders] == ["czn"]
    dialog = ProfileFoldersDialog(config, folders)
    try:
        dialog._delete(folders, {}, [])
        assert not game.exists()
    finally:
        dialog.deleteLater()


def test_a_folder_that_cannot_be_read_counts_as_recovered(tmp_path, monkeypatch):
    def refuse(_path):
        raise PermissionError("no")

    monkeypatch.setattr(profilefolders.os, "listdir", refuse)
    assert profilefolders.recovered_copy(tmp_path / "config.json")


def _measured(qapp, config) -> DiskSpacePanel:
    panel = DiskSpacePanel()
    panel.load(config)
    panel.refresh()
    assert _wait(qapp, lambda: panel.runners_found is not None)
    return panel


def _old_runner() -> None:
    folder = runners.paths.runners_dir() / "dwproton-11.0-15-x86_64"
    make_runner(folder)


def test_the_start_after_a_recovery_calls_no_runner_unused(qapp, tmp_path, game):
    _old_runner()
    config = _second_start(tmp_path / "config.json")
    assert runners.unused_old_runners(config.profiles)  # it looks unused without the games
    panel = _measured(qapp, config)
    try:
        assert not panel.runners_found
        assert profilefolders.recovered_copy(config.path) in panel.runners_label.text()
    finally:
        panel.deleteLater()


def test_a_missing_settings_file_offers_nothing_and_says_so(qapp, tmp_path, game):
    """The settings are gone and no copy of them was left."""
    _old_runner()
    panel = _measured(qapp, Config.load(tmp_path / "config.json"))
    try:
        assert not panel.folders_found and not panel.review_button.isEnabled()
        assert not panel.runners_found
        for label in (panel.folders_label, panel.runners_label):
            assert "config.json" in label.text() and "missing" in label.text()
    finally:
        panel.deleteLater()


def test_a_first_start_without_data_shows_no_alarming_text(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: tmp_path / "runners")
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    panel = _measured(qapp, Config.load(tmp_path / "config.json"))
    try:
        assert panel.folders_label.text() == "Folders of removed games · 0 B"
        assert panel.runners_label.text() == "Unused runners · 0 B"
    finally:
        panel.deleteLater()


def test_an_open_review_deletes_nothing_once_the_settings_are_gone(qapp, tmp_path, game):
    config = Config.load(tmp_path / "config.json")
    config.save()
    dialog = ProfileFoldersDialog(config, profilefolders.find({}, []))
    try:
        config.path.unlink()
        dialog._delete(list(dialog._folders), {}, [])
        assert (game / "prefix" / "save.dat").is_file()
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("known", [True, False])
def test_a_new_runner_retires_no_old_one_while_the_games_are_unknown(
    tmp_path, game, monkeypatch, known
):
    from types import SimpleNamespace

    from nadare.gui.main_window_parts import cleanup

    if known:
        config = Config.load(tmp_path / "config.json")
        config.save()
    else:
        config = _second_start(tmp_path / "config.json")
    ran = []
    monkeypatch.setattr(cleanup.runnercleanup, "after_download", lambda *a: ran.append(a))
    cleanup.CleanupMixin._clean_old_runners(SimpleNamespace(config=config), tmp_path / "new")
    assert bool(ran) is known
