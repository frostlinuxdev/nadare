# SPDX-License-Identifier: GPL-3.0-or-later
"""Backend switches beside Play and the Silver Palace Graphics API choice."""

from contextlib import contextmanager

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nadare.backends.direct_silverpalace import DIRECT_OPTION
from nadare.core import backends, graphicsapi
from nadare.core.config import Config
from nadare.core.events import Event
from nadare.gui.main_window import MainWindow

KIND = "direct-silverpalace"


@pytest.fixture
def window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("palace", backend=KIND)
    config.add_profile("other", backend="direct-wuwa")
    monkeypatch.setattr(MainWindow, "_probe_all", lambda self: None)
    win = MainWindow(config)
    monkeypatch.setattr(win, "_start", lambda *a, **kw: False)
    monkeypatch.setattr(win, "_sandbox_ready_answer", True)
    yield win
    win.close()
    win.deleteLater()
    app.processEvents()


def test_silver_palace_graphics_choice_matches_settings(window, tmp_path):
    window.config.profiles["palace"]["graphics_api"] = "dx11"
    window.open_game("palace")
    combo = window.game.graphics_combo
    assert not combo.isHidden()
    assert [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] == list(
        graphicsapi.choices(KIND)
    )
    assert combo.currentData() == "dx11"
    combo.setCurrentIndex(combo.findData("dx12"))
    assert Config.load(tmp_path / "config.json").profiles["palace"]["graphics_api"] == "dx12"


def test_switch_reads_the_profile_and_saves_under_lock(window, tmp_path, monkeypatch):
    profile = window.config.profiles["palace"]
    window.open_game("palace")
    switch = window.game.page_switches[DIRECT_OPTION]
    assert switch.text() == "Start without the launcher"
    assert not switch.isHidden() and switch.isChecked()
    assert DIRECT_OPTION not in profile
    locked, save = window.config.locked, Config.save
    writes = []
    inside = False

    @contextmanager
    def watch_lock():
        nonlocal inside
        with locked():
            inside = True
            yield
            inside = False

    def watch_save(config):
        writes.append((inside, config.profiles["palace"][DIRECT_OPTION]))
        return save(config)

    monkeypatch.setattr(window.config, "locked", watch_lock)
    monkeypatch.setattr(Config, "save", watch_save)
    switch.click()
    assert writes == [(True, False)]
    assert Config.load(tmp_path / "config.json").profiles["palace"][DIRECT_OPTION] is False
    window.open_game("other")
    assert not window.game.page_switches
    window.game.page_option_toggled.emit(DIRECT_OPTION, True)
    assert DIRECT_OPTION not in window.config.profiles["other"]
    window.open_game("palace")
    assert not window.game.page_switches[DIRECT_OPTION].isChecked()


def test_backend_can_turn_the_switch_off_during_play(window):
    window.config.data["notify_when_done"] = False
    window.open_game("palace")
    window._on_busy("palace", "launch", True)
    assert not window.game.page_switches[DIRECT_OPTION].isEnabled()
    window.config.profiles["palace"][DIRECT_OPTION] = False
    window._on_event("palace", Event("log", "Launcher", data={"notify": "Start Game"}))
    assert not window.game.page_switches[DIRECT_OPTION].isChecked()
    window._on_busy("palace", "launch", False)


def test_switch_refreshes_when_play_finishes_without_a_notice(window):
    window.open_game("palace")
    window.config.profiles["palace"][DIRECT_OPTION] = False
    window._on_busy("palace", "launch", False)
    assert not window.game.page_switches[DIRECT_OPTION].isChecked()


@pytest.mark.parametrize("before", [{}, {DIRECT_OPTION: False}])
def test_failed_save_restores_the_switch_and_the_key(window, monkeypatch, before):
    profile = window.config.profiles["palace"]
    profile.update(before)
    window.open_game("palace")
    warnings = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: warnings.append(args[2]))

    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(window.config, "save", fail)
    window.game.page_switches[DIRECT_OPTION].click()
    assert {k: v for k, v in profile.items() if k == DIRECT_OPTION} == before
    assert window.game.page_switches[DIRECT_OPTION].isChecked() is before.get(DIRECT_OPTION, True)
    assert len(warnings) == 1 and "disk full" in warnings[0]


def test_backend_selects_only_its_declared_boolean_options(window, monkeypatch):
    backend = backends.get("direct-wuwa")
    options = (
        backends.Option("first", "First", "bool", default=True),
        backends.Option("second", "Second", "bool", default=False),
        backends.Option("hidden", "Hidden", "bool"),
        backends.Option("text", "Text", "text"),
    )
    monkeypatch.setattr(backend, "options", options)
    keys = ("first", "second", "text", "missing")
    monkeypatch.setattr(backend, "page_options", keys, raising=False)
    profile = window.config.profiles["other"]
    profile["extra"] = {"first": "off"}
    window.open_game("other")
    switches = window.game.page_switches
    assert set(switches) == {"first", "second"}
    assert not switches["first"].isChecked()
    switches["first"].click()
    assert profile["first"] is True and "second" not in profile
    window.game.page_option_toggled.emit("text", True)
    assert "text" not in profile
