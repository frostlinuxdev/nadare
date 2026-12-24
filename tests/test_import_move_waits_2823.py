# SPDX-License-Identifier: GPL-3.0-or-later
"""#2823: "Move into a library" is off, and says why, until the game is known not to run."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from _parts_patch import patch_everywhere  # noqa: E402
from PyQt6.QtCore import QThreadPool  # noqa: E402

from nadare.core.config import Config  # noqa: E402
from nadare.gui import settings as settings_mod  # noqa: E402

WAIT = "Available once Nadare has confirmed the game is not running."


def _settle(qapp):
    QThreadPool.globalInstance().waitForDone(10000)
    for _ in range(8):
        qapp.processEvents()


@pytest.fixture
def load(tmp_path, qapp, monkeypatch):
    install = tmp_path / "old" / "WW"
    install.mkdir(parents=True)
    prefix = tmp_path / "old" / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    config = Config.load(tmp_path / "config.json")
    config.add_profile(
        "wuwa", backend="direct-wuwa", title="Wuthering Waves",
        install_dir=str(install), prefix=str(prefix),
    )
    page = settings_mod.SettingsPage()

    def run(status):
        patch_everywhere(
            monkeypatch, settings_mod, "create_backend",
            lambda profile, config: SimpleNamespace(status=status),
        )
        page.load(config, "wuwa")
        return page

    yield run
    page.deleteLater()
    qapp.processEvents()


def test_it_is_off_until_the_status_answers_then_on(load, qapp):
    page = load(lambda: SimpleNamespace(state="installed", data={}))
    assert not page.import_move_button.isHidden()
    assert not page.import_move_button.isEnabled()
    assert page.import_move_button.toolTip() == WAIT
    _settle(qapp)
    assert page.import_move_button.isEnabled()
    assert "one of your libraries" in page.import_move_button.toolTip()


def test_it_stays_off_while_the_game_runs(load, qapp):
    page = load(lambda: SimpleNamespace(state="running", data={"running": True}))
    _settle(qapp)
    assert not page._game_idle
    assert not page.import_move_button.isEnabled()
    assert page.import_move_button.toolTip() == WAIT


def test_it_stays_off_when_the_status_is_unknown(load, qapp):
    def fail():
        raise RuntimeError("no answer")

    page = load(fail)
    _settle(qapp)
    assert not page.import_move_button.isEnabled()
    assert page.import_move_button.toolTip() == WAIT


def test_it_is_off_while_a_move_runs(load, qapp):
    page = load(lambda: SimpleNamespace(state="installed", data={}))
    _settle(qapp)
    page._set_moving(True)
    assert not page.import_move_button.isEnabled()
    assert not page.move_button.isEnabled()
    page._set_moving(False)
    assert page.import_move_button.isEnabled()
    assert page.move_button.isEnabled()
