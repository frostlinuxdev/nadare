# SPDX-License-Identifier: GPL-3.0-or-later
"""#2288: Settings must not show stray top-level location buttons for non-prefix games."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtCore import QEvent, QThreadPool
    from PyQt6.QtWidgets import QApplication, QPushButton
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from _parts_patch import patch_everywhere

from nadare.core.config import Config
from nadare.gui import settings as settings_mod
from nadare.gui.settings import SettingsPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _settle(qapp) -> None:
    QThreadPool.globalInstance().waitForDone(5000)
    for _ in range(5):
        qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    qapp.processEvents()


def _visible_top_level_buttons() -> list[QPushButton]:
    return [
        w for w in QApplication.topLevelWidgets() if isinstance(w, QPushButton) and w.isVisible()
    ]


def _make_config(tmp_path) -> Config:
    config = Config.load(tmp_path / "config.json")
    osu_dir = tmp_path / "Games" / "Nadare" / "osu!"
    bd2_dir = tmp_path / "Games" / "Nadare" / "Brown Dust 2"
    config.add_profile(
        "osu",
        backend="native-osu",
        title="osu!",
        install_dir=str(osu_dir / "install"),
        owned_dirs=[str(osu_dir)],
        owned_trees=["install_dir"],
    )
    config.add_profile(
        "bd2",
        backend="direct-bd2",
        title="Brown Dust 2",
        install_dir=str(bd2_dir / "install"),
        prefix=str(bd2_dir / "prefix"),
        owned_dirs=[str(bd2_dir)],
        owned_trees=["install_dir", "prefix"],
    )
    config.save()
    return config


@pytest.fixture
def rig(tmp_path, qapp, monkeypatch):
    state = {"value": "not_installed"}
    patch_everywhere(
        monkeypatch,
        settings_mod,
        "create_backend",
        lambda profile, config: SimpleNamespace(
            status=lambda: SimpleNamespace(state=state["value"], data={})
        ),
    )
    config = _make_config(tmp_path)
    page = SettingsPage()
    page.show()
    _settle(qapp)
    try:
        yield SimpleNamespace(config=config, page=page, state=state)
    finally:
        page.deleteLater()
        # Clean up any leaked parentless buttons (on unfixed code) so tests stay independent.
        for widget in list(QApplication.topLevelWidgets()):
            if isinstance(widget, QPushButton):
                widget.close()
                widget.deleteLater()
        _settle(qapp)


def test_non_prefix_catalog_game_has_no_stray_top_level_button(rig, qapp):
    """Opening Settings for osu! (native-osu) must not pop up a top-level Change location button."""
    rig.page.load(rig.config, "osu")
    _settle(qapp)

    assert _visible_top_level_buttons() == []
    assert not rig.page.change_location_button.isVisible()
    assert not rig.page.move_button.isVisible()
    assert not rig.page.relink_button.isVisible()
    assert not rig.page.change_location_button.isWindow()
    assert not rig.page.move_button.isWindow()
    assert not rig.page.relink_button.isWindow()


def test_switching_between_wine_catalog_and_non_prefix_game_keeps_buttons_contained(rig, qapp):
    """Switching Wine catalog -> osu! -> Wine catalog leaks no stray buttons."""
    options_tab = rig.page.tabs.widget(1)

    # 1. Wine catalog game (not installed): Change location button sits in the page and is shown.
    rig.page.load(rig.config, "bd2")
    _settle(qapp)
    assert _visible_top_level_buttons() == []
    assert rig.page._options_host.isAncestorOf(rig.page.change_location_button)
    assert rig.page.change_location_button.isVisibleTo(options_tab)

    # 2. Switch to osu! (no prefix option): no stray top-level buttons; buttons stay hidden.
    rig.page.load(rig.config, "osu")
    _settle(qapp)
    assert _visible_top_level_buttons() == []
    assert not rig.page.change_location_button.isVisible()
    assert not rig.page.change_location_button.isVisibleTo(rig.page)
    assert not rig.page.move_button.isVisibleTo(rig.page)
    assert not rig.page.relink_button.isVisibleTo(rig.page)

    # 3. Switch back to Wine catalog game (not installed): buttons work in the page again.
    rig.page.load(rig.config, "bd2")
    _settle(qapp)
    assert _visible_top_level_buttons() == []
    assert rig.page._options_host.isAncestorOf(rig.page.change_location_button)
    assert rig.page.change_location_button.isVisibleTo(options_tab)

    # 4. Installed Wine catalog game: Move / Relink show in the page; switching to osu! hides them.
    rig.state["value"] = "installed"
    rig.page.load(rig.config, "bd2")
    _settle(qapp)
    assert _visible_top_level_buttons() == []
    assert rig.page._options_host.isAncestorOf(rig.page.move_button)
    assert rig.page.move_button.isVisibleTo(options_tab)
    assert rig.page.relink_button.isVisibleTo(options_tab)

    rig.page.load(rig.config, "osu")
    _settle(qapp)
    assert _visible_top_level_buttons() == []
    assert not rig.page.change_location_button.isVisible()
    assert not rig.page.move_button.isVisible()
    assert not rig.page.relink_button.isVisible()


def test_rebuilding_non_prefix_game_does_not_accumulate_hidden_location_buttons(rig, qapp):
    """Repeatedly rebuilding Settings must not leave orphaned location buttons on SettingsPage."""
    for _ in range(4):
        rig.page.load(rig.config, "osu")
        _settle(qapp)
        rig.page.load(rig.config, "bd2")
        _settle(qapp)

    direct_change_buttons = [
        w for w in rig.page.findChildren(QPushButton) if w.text() == "Change location…"
    ]
    assert len(direct_change_buttons) == 1
    assert direct_change_buttons[0] is rig.page.change_location_button
    assert _visible_top_level_buttons() == []


def test_locked_prefix_state_still_hides_unplaced_location_buttons(rig, qapp):
    """Even if _set_prefix_locked(True) runs without a prefix option, buttons stay hidden."""
    rig.page.load(rig.config, "osu")
    _settle(qapp)

    rig.page._set_prefix_locked(True)
    _settle(qapp)

    assert _visible_top_level_buttons() == []
    assert not rig.page.move_button.isVisible()
    assert not rig.page.relink_button.isVisible()
    assert not rig.page.change_location_button.isVisible()
