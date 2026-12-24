# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Add game links that say "use the default" really go back to the default folders."""

from __future__ import annotations

import pytest

from nadare.core.config import Config
from nadare.gui.add_game import AddGameDialog


@pytest.fixture
def make(tmp_path, qapp):
    dialogs = []

    def build(kind: str) -> AddGameDialog:
        dialog = AddGameDialog(
            Config.load(tmp_path / "config.json"), data_root=tmp_path / "data", kind=kind
        )
        dialogs.append(dialog)
        return dialog

    yield build
    for dialog in dialogs:
        dialog.close()
        dialog.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize("kind", ["arknights-yostar", "direct-bd2"])
def test_use_the_default_location_forgets_the_picked_folder(make, tmp_path, kind):
    dialog = make(kind)
    folder, prefix = dialog.folder.text(), dialog.prefix.text()
    dialog.location_toggle.click()
    dialog.set_install_dir(str(tmp_path / "Games"))
    assert dialog.location_toggle.text() == "Use the default location"
    dialog.location_toggle.click()
    assert (dialog.folder.text(), dialog.prefix.text()) == (folder, prefix)
    name = dialog.create_profile()
    assert dialog.config.profile(name)["install_dir"] == folder


def test_a_prefix_only_game_forgets_its_picked_folder_too(make, tmp_path):
    dialog = make("stove-czn")
    prefix = dialog.prefix.text()
    dialog.location_toggle.click()
    dialog.set_prefix(str(tmp_path / "Games"))
    dialog.location_toggle.click()
    name = dialog.create_profile()
    assert dialog.config.profile(name)["prefix"] == prefix


def test_use_the_matching_prefix_forgets_the_picked_prefix(make, tmp_path):
    dialog = make("arknights-yostar")
    dialog.location_toggle.click()
    dialog.set_install_dir(str(tmp_path / "Games"))
    matching = dialog.prefix.text()
    dialog.prefix_toggle.click()
    dialog.set_prefix(str(tmp_path / "elsewhere"))
    assert dialog.prefix_toggle.text() == "Use the matching prefix folder"
    dialog.prefix_toggle.click()
    assert dialog.prefix.text() == matching
    assert dialog.folder.text() == str(tmp_path / "Games")  # the game folder stays picked


def test_opening_the_location_changes_nothing(make):
    dialog = make("arknights-yostar")
    before = (dialog.folder.text(), dialog.prefix.text())
    dialog.location_toggle.click()
    dialog.prefix_toggle.click()
    assert (dialog.folder.text(), dialog.prefix.text()) == before
