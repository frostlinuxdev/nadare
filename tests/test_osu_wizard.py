# SPDX-License-Identifier: GPL-3.0-or-later
"""The Add Game wizard lays out osu!(lazer) as a native game: no prefix, one install folder.

The dialog offers it in this build (#2127).
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import Config
from nadare.gui import add_game


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture
def offered():
    """What the wizard offers in this build."""
    return add_game


def test_the_wizard_creates_a_game_folder_with_no_wine_prefix(tmp_path, qapp, offered):
    config = Config.load(tmp_path / "config.json")
    dialog = offered.AddGameDialog(config, kind="native-osu", data_root=tmp_path / "data")
    try:
        assert dialog.create_profile() == "osu"
        profile = config.profiles["osu"]
        assert profile["backend"] == "native-osu"
        # The game folder holds install/ (the AppImage), and nothing asks for a Wine prefix.
        assert Path(profile["install_dir"]) == tmp_path / "data" / "osu" / "install"
        assert not profile.get("prefix")  # no Wine prefix at all
        assert profile["owned_trees"] == ["install_dir"]
    finally:
        dialog.deleteLater()
        qapp.processEvents()


def test_a_picked_library_keeps_nadares_own_install_tree(tmp_path, qapp, offered):
    """A picked library gets Nadare's own game tree, as a Wine game does."""
    config = Config.load(tmp_path / "config.json")
    dialog = offered.AddGameDialog(config, kind="native-osu", data_root=tmp_path / "data")
    library = tmp_path / "library"
    library.mkdir()
    try:
        dialog.set_install_dir(library)
        assert dialog.create_profile() == "osu"
        profile = config.profiles["osu"]
        assert Path(profile["install_dir"]) == library / "Nadare" / "osu!" / "install"
        assert profile["owned_dirs"] == [str(library / "Nadare" / "osu!")]
        assert not profile.get("prefix")
    finally:
        dialog.deleteLater()
        qapp.processEvents()


def test_the_wizard_shows_no_wine_prefix_field_for_osu(tmp_path, qapp, offered):
    config = Config.load(tmp_path / "config.json")
    dialog = offered.AddGameDialog(config, kind="native-osu", data_root=tmp_path / "data")
    try:
        dialog.show()
        dialog.location_toggle.click()
        assert dialog.folder.text().endswith("/install")
        assert dialog.prefix_row.isHidden()
        assert dialog.prefix_toggle.isHidden()
    finally:
        dialog.close()
        dialog.deleteLater()
        qapp.processEvents()


def test_the_remove_dialog_says_the_osu_folder_stays(tmp_path, qapp, monkeypatch):
    """Uninstall deletes the game folder; osu!'s beatmaps live elsewhere and stay."""
    from PyQt6.QtWidgets import QMessageBox

    from nadare.gui.main_window import MainWindow

    config = Config.load(tmp_path / "config.json")
    config.add_profile("osu", backend="native-osu", title="osu!", install_dir=str(tmp_path / "g"))
    config.save()
    window = MainWindow(config)
    seen: dict[str, str] = {}

    def fake_exec(box):
        seen["info"] = box.informativeText()
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    try:
        window._on_remove_requested("osu")
        assert "~/.local/share/osu" in seen["info"]
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_update_and_repair_say_osu_does_both_itself(qapp):
    """Both stay greyed out for osu!, and say why instead of looking broken (#2127)."""
    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    view = GameView()
    view.set_profile("osu", {"backend": "native-osu", "title": "osu!"})
    view.set_status(Status("installed", data={"can_update": False}))
    assert not view.update_btn.isEnabled()
    assert not view.repair_btn.isEnabled()
    assert "updates and repairs itself" in view.update_btn.toolTip()
    assert "updates and repairs itself" in view.repair_btn.toolTip()
