# SPDX-License-Identifier: GPL-3.0-or-later
"""Edge-case and acceptance tests for per-game log folders and Settings log path (#1875)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nadare.core import paths, runlog
from nadare.core.config import Config
from nadare.gui import logs_dialog
from nadare.gui.game_view import GameView
from nadare.gui.logs_dialog import LogsDialog
from nadare.gui.settings import SettingsPage


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def opened(monkeypatch):
    urls: list[str] = []
    monkeypatch.setattr(
        logs_dialog.QDesktopServices, "openUrl", lambda url: urls.append(url.toLocalFile()) or True
    )
    return urls


def _write_run(logs: Path, profile: str, operation: str = "launch") -> Path:
    folder = logs / runlog.game_id(profile)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{operation}-20261127-100000.log"
    path.write_text("run\n", encoding="utf-8")
    return path


def test_open_folder_creates_missing_logs_root_before_opening(qapp, tmp_path, opened):
    """When the logs root does not exist yet, Open folder creates it instead of opening nothing."""
    logs = tmp_path / "missing-logs"
    assert not logs.exists()
    dlg = LogsDialog(["G"], profile="G", directory=logs, follow=False)
    try:
        dlg._open_folder()
    finally:
        dlg.close()
    assert opened == [str(logs)]
    assert logs.is_dir()


def test_open_folder_never_opens_when_logs_root_cannot_be_created(qapp, tmp_path, opened):
    """Fallback guard: if the target folder cannot be created, openUrl is never called."""
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory\n", encoding="utf-8")
    logs = blocker / "logs"
    dlg = LogsDialog(["G"], profile="G", directory=logs, follow=False)
    try:
        dlg._open_folder()
    finally:
        dlg.close()
    assert opened == []


def test_refresh_updates_folder_tooltip_when_game_folder_appears(qapp, tmp_path, opened):
    """When a game writes its first log while the dialog is open, refresh updates the tooltip."""
    logs = tmp_path / "logs"
    logs.mkdir()
    dlg = LogsDialog(["G"], profile="G", directory=logs, follow=False)
    try:
        game_dir = logs / runlog.game_id("G")
        assert str(game_dir) not in dlg.folder.toolTip()
        assert str(logs) in dlg.folder.toolTip()

        _write_run(logs, "G")
        dlg.refresh()

        assert str(game_dir) in dlg.folder.toolTip()
    finally:
        dlg.close()


def test_game_view_open_logs_opens_games_own_folder_or_falls_back(
    qapp, tmp_path, monkeypatch, opened
):
    """GameView's Open logs opens that game's folder when present, else the general logs folder."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    logs = paths.logs_dir()
    logs.mkdir(parents=True)

    view = GameView()
    try:
        view.set_profile("Blue Archive", {"title": "Blue Archive", "backend": "wine"})
        # Before any runs: falls back to general logs folder.
        view._open_logs()
        view._logs_dialog._open_folder()
        view._logs_dialog.close()

        # After a run creates the game's hashed folder: opens that game's folder.
        run = _write_run(logs, "Blue Archive")
        view._open_logs()
        view._logs_dialog._open_folder()
        view._logs_dialog.close()
    finally:
        view.deleteLater()
        qapp.processEvents()

    assert opened == [str(logs), str(run.parent)]


def test_settings_shows_selectable_flatpak_host_log_path_and_open_button(
    qapp, tmp_path, monkeypatch
):
    """Settings shows the Flatpak host logs path as selectable text and wires Open logs."""
    flatpak_state = tmp_path / ".var" / "app" / "io.github.frostlinuxdev.Nadare" / "state"
    monkeypatch.setenv("NADARE_FLATPAK", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(flatpak_state))

    config = Config.load(tmp_path / "config.json")
    config.profiles["Blue Archive"] = {"backend": "wine", "title": "Blue Archive"}

    page = SettingsPage()
    requested: list[str] = []
    page.logs_requested.connect(requested.append)
    try:
        page.load(config, "Blue Archive")
        expected = paths.logs_dir() / runlog.game_id("Blue Archive")
        assert ".var/app/io.github.frostlinuxdev.Nadare/state" in str(expected)
        assert str(expected) in page.note.text()
        assert bool(page.note.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse)
        assert str(expected) in page.logs_button.toolTip()

        page.logs_button.click()
        assert requested == ["Blue Archive"]

        # Neighbouring case: app-only Settings keeps Open logs visible and points to the
        # general Flatpak host logs path while hiding Uninstall/remove (#2503).
        page.load_app_only(config)
        assert not page.logs_button.isHidden()
        assert page.remove_button.isHidden()
        assert str(paths.logs_dir()) in page.note.text()
        assert str(expected) not in page.note.text()
        assert str(paths.logs_dir()) in page.logs_button.toolTip()
        assert str(expected) not in page.logs_button.toolTip()
    finally:
        page.deleteLater()
        qapp.processEvents()
