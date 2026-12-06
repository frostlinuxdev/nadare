# SPDX-License-Identifier: GPL-3.0-or-later
"""#1947: the global GPU picker in Settings."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import graphics
from nadare.core.config import Config
from nadare.gui.settings import SettingsPage

AMD = graphics.GpuDevice(
    name="AMD Radeon RX 7900 XTX", kind="discrete", pci="0000:03:00.0", ids="1002:744c"
)
INTEL = graphics.GpuDevice(
    name="Intel UHD Graphics 730", kind="integrated", pci="0000:00:02.0", ids="8086:4692"
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _two_gpus(monkeypatch):
    monkeypatch.setattr(graphics, "enumerate_gpus", lambda **_kw: (INTEL, AMD))


@pytest.fixture
def page(qapp):
    widget = SettingsPage()
    yield widget
    widget.deleteLater()
    qapp.processEvents()


def _items(combo):
    return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]


def test_the_combo_lists_automatic_and_every_card(tmp_path, page):
    page.load_app_only(Config.load(tmp_path / "config.json"))
    assert _items(page.gpu) == [
        ("Automatic", ""),
        ("Intel UHD Graphics 730 (integrated)", INTEL.key),
        ("AMD Radeon RX 7900 XTX (discrete)", AMD.key),
    ]


def test_automatic_is_selected_by_default(tmp_path, page):
    page.load_app_only(Config.load(tmp_path / "config.json"))
    assert page.gpu.currentData() == ""


def test_a_saved_card_is_selected(tmp_path, page):
    config = Config.load(tmp_path / "config.json")
    config.data["gpu"] = AMD.key
    page.load_app_only(config)
    assert page.gpu.currentData() == AMD.key


def test_choosing_a_card_saves_it_by_its_key(tmp_path, page):
    config = Config.load(tmp_path / "config.json")
    page.load_app_only(config)
    page.gpu.setCurrentIndex(page.gpu.findData(AMD.key))
    page.save()
    assert config.data["gpu"] == "0000:03:00.0|1002:744c"


def test_going_back_to_automatic_removes_the_key(tmp_path, page):
    config = Config.load(tmp_path / "config.json")
    config.data["gpu"] = AMD.key
    page.load_app_only(config)
    page.gpu.setCurrentIndex(page.gpu.findData(""))
    page.save()
    assert "gpu" not in config.data


def test_a_saved_card_this_pc_does_not_have_is_kept_and_marked(tmp_path, page):
    config = Config.load(tmp_path / "config.json")
    config.data["gpu"] = "0000:09:00.0|10de:2504"
    page.load_app_only(config)
    assert page.gpu.currentData() == "0000:09:00.0|10de:2504"
    assert "not present" in page.gpu.currentText()
    page.save()
    assert config.data["gpu"] == "0000:09:00.0|10de:2504"


def test_changing_the_card_counts_as_an_unsaved_change(tmp_path, page):
    page.load_app_only(Config.load(tmp_path / "config.json"))
    assert page._has_unsaved_changes() is False
    page.gpu.setCurrentIndex(page.gpu.findData(AMD.key))
    assert page._has_unsaved_changes() is True
