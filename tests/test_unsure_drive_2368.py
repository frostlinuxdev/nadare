# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2368: when an empty folder may be a drive that is not connected, the user chooses.

An empty folder right in /mnt on the system disk reads as a drive that is not connected
(``missing_folder``). The user can say they removed the game: the path is saved in the profile,
the check stops guessing for it, and Install works again. Drives named in fstab or autofs
(``unmounted_drive``) are known, not guessed, and stay refused.
"""

from __future__ import annotations

import os

import pytest

from nadare.core.backends import Status
from tests.test_b33_compat_2364 import _root


def _profile(**extra):
    return {"last_played": "2026-12-01T10:00:00", **extra}


def _library(root):
    folder = root / "mnt" / "Games"
    folder.mkdir(parents=True)
    return folder / "Genshin"


def test_an_emptied_library_in_mnt_on_the_system_disk_is_unsure_and_names_both_choices(
    tmp_path, monkeypatch
):
    from nadare.core import storage

    game = _library(_root(tmp_path, monkeypatch))
    problem = storage.check_profile_storage(_profile(), install_dir=game)
    assert problem is not None and problem.reason == "missing_folder"
    assert "connect" in problem.message.lower()
    assert "install again" in problem.message.lower()
    status = storage.missing_status(problem)
    assert status.data["storage_unsure"] is True
    assert status.data["can_install"] is False


def test_a_folder_the_user_removed_reads_as_not_there_and_install_works(tmp_path, monkeypatch):
    from nadare.core import storage

    game = _library(_root(tmp_path, monkeypatch))
    profile = _profile()
    storage.mark_removed_here(profile, game)
    storage.mark_removed_here(profile, str(game) + "/")
    assert profile[storage.REMOVED_HERE_KEY] == [str(game)]
    assert storage.check_profile_storage(profile, install_dir=game) is None


def test_the_mark_is_for_that_path_only(tmp_path, monkeypatch):
    from nadare.core import storage

    root = _root(tmp_path, monkeypatch)
    game = _library(root)
    profile = _profile()
    storage.mark_removed_here(profile, root / "mnt" / "Games" / "Other")
    problem = storage.check_profile_storage(profile, install_dir=game)
    assert problem is not None and problem.reason == "missing_folder"


def test_a_bad_mark_value_is_ignored(tmp_path, monkeypatch):
    from nadare.core import storage

    game = _library(_root(tmp_path, monkeypatch))
    profile = _profile(**{storage.REMOVED_HERE_KEY: "not a list"})
    problem = storage.check_profile_storage(profile, install_dir=game)
    assert problem is not None and problem.reason == "missing_folder"
    storage.mark_removed_here(profile, game)
    assert profile[storage.REMOVED_HERE_KEY] == [str(game)]


def test_a_drive_named_in_fstab_stays_refused_even_when_marked(tmp_path, monkeypatch):
    from nadare.core import storage

    root = _root(tmp_path, monkeypatch)
    drive = root / "mnt" / "games"
    drive.mkdir(parents=True)
    (tmp_path / "fstab").write_text(f"UUID=abcd {drive} ext4 nofail 0 2\n", encoding="utf-8")
    storage.clear_cache()
    game = drive / "Genshin"
    profile = _profile()
    storage.mark_removed_here(profile, game)
    problem = storage.check_profile_storage(profile, install_dir=game)
    assert problem is not None and problem.reason == "unmounted_drive"
    status = storage.missing_status(problem)
    assert status.data["storage_unsure"] is False


# ---- GUI: REFRESH on an unsure drive asks ----------------------------------------------------


def _unsure_status(path: str) -> Status:
    return Status(
        state="error",
        message="Game folder is not available",
        data={
            "storage_missing": True,
            "storage_unsure": True,
            "missing_path": path,
            "can_install": False,
        },
    )


@pytest.fixture
def view():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.game_view import GameView

    _app = QApplication.instance() or QApplication([])
    view = GameView()
    view.set_profile("gi", {"backend": "direct-genshin", "title": "Genshin Impact"})
    return view


def test_refresh_on_an_unsure_drive_can_mark_the_folder_removed(view, monkeypatch):
    view.set_status(_unsure_status("/mnt/Games/Genshin"))
    assert view.primary.text() == "REFRESH"
    asked: list[str] = []
    monkeypatch.setattr(view, "_ask_unsure_drive", lambda path: asked.append(path) or "removed")
    marked: list[tuple[str, str]] = []
    view.removed_here_requested.connect(lambda profile, path: marked.append((profile, path)))
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.primary.click()
    assert asked == ["/mnt/Games/Genshin"]
    assert marked == [("gi", "/mnt/Games/Genshin")]
    assert emitted == []


def test_refresh_on_an_unsure_drive_can_check_again(view, monkeypatch):
    view.set_status(_unsure_status("/mnt/Games/Genshin"))
    monkeypatch.setattr(view, "_ask_unsure_drive", lambda path: "check")
    marked: list[tuple[str, str]] = []
    view.removed_here_requested.connect(lambda profile, path: marked.append((profile, path)))
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.primary.click()
    assert marked == []
    assert emitted == ["status"]


def test_refresh_on_an_unsure_drive_can_be_cancelled(view, monkeypatch):
    view.set_status(_unsure_status("/mnt/Games/Genshin"))
    monkeypatch.setattr(view, "_ask_unsure_drive", lambda path: "")
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.primary.click()
    assert emitted == []
    assert view.primary.isEnabled()


def test_refresh_on_a_known_unmounted_drive_does_not_ask(view, monkeypatch):
    status = _unsure_status("/mnt/games/Genshin")
    status.data["storage_unsure"] = False
    view.set_status(status)
    monkeypatch.setattr(view, "_ask_unsure_drive", lambda path: pytest.fail("asked"))
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.primary.click()
    assert emitted == ["status"]
