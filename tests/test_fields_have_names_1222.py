# SPDX-License-Identifier: GPL-3.0-or-later
"""#2671: every field in the window has a name a screen reader can say."""

import pytest
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QWidget,
)

from nadare.core.config import Config
from nadare.gui.add_game import AddGameDialog
from nadare.gui.game_view import GameView
from nadare.gui.logs_dialog import LogsDialog
from nadare.gui.runners_dialog import RunnerDownload
from nadare.gui.settings import SettingsPage


def _unnamed(page: QWidget) -> list[str]:
    labelled = {label.buddy() for label in page.findChildren(QLabel) if label.buddy() is not None}
    for form in page.findChildren(QFormLayout):
        for row in range(form.rowCount()):
            field = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
            if field and field.widget() is not None and form.labelForField(field.widget()):
                labelled.add(field.widget())
    missing = []
    for kind in (QComboBox, QLineEdit, QAbstractSpinBox):
        for field in page.findChildren(kind):
            if isinstance(field.parentWidget(), (QAbstractSpinBox, QComboBox)):
                continue  # Qt's own edit part: the field around it has the name
            if field not in labelled and not field.accessibleName():
                near = field.toolTip() or field.parentWidget().objectName()
                missing.append(f"{type(field).__name__} {field.objectName()} {near[:50]}")
    return missing


@pytest.mark.parametrize("kind", ["direct-wuwa", "wine", "azurpromilia-jp-yostar"])
def test_settings_fields_have_names(tmp_path, kind):
    QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.profiles["game"] = {"backend": kind}
    page = SettingsPage()
    try:
        page.load(config, "game")
        assert _unnamed(page) == []
    finally:
        page.deleteLater()


def test_game_page_fields_have_names():
    QApplication.instance() or QApplication([])
    view = GameView()
    try:
        assert _unnamed(view) == []
    finally:
        view.deleteLater()


def test_dialog_fields_have_names(tmp_path):
    QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    dialogs = [
        AddGameDialog(config, data_root=tmp_path),
        LogsDialog(["game"], directory=tmp_path, follow=False),
        RunnerDownload(),
    ]
    try:
        assert [name for dialog in dialogs for name in _unnamed(dialog)] == []
    finally:
        for dialog in dialogs:
            dialog.deleteLater()
