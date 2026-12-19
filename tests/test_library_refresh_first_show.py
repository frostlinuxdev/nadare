# SPDX-License-Identifier: GPL-3.0-or-later
"""The Library grid is built when it is shown, not while a game page starts."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import Config
from nadare.gui.main_window import PAGE_GAME, PAGE_LIBRARY, MainWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_starting_on_a_game_waits_to_build_library_cards_until_library_is_shown(tmp_path, qapp):
    config = Config.load(tmp_path / "config.json")
    config.add_profile(
        "sample",
        backend="wine",
        title="Sample",
        prefix=str(tmp_path / "prefix"),
        install_dir=str(tmp_path / "game"),
        exe_name="missing.exe",
    )
    config.set_active("sample")
    window = MainWindow(config)
    try:
        qapp.processEvents()
        assert window.stack.currentIndex() == PAGE_GAME
        assert window.library._card_widgets == {}
        window.show_library()
        assert window.stack.currentIndex() == PAGE_LIBRARY
        assert set(window.library._cards) == {"sample"}
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
