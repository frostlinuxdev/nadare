# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Installing a game again ends the record of the Uninstall that was cut off.

The record stayed in the profile for good. An update interrupted much later then said "Uninstall
did not finish" and sent the player to delete a healthy game, and Uninstall skipped its check that
the game's drive is connected.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core import operation_policy, pending, removal
from nadare.core.backends import BackendError, Status
from nadare.core.config import Config

INTERRUPTED = Status(
    state="not_installed",
    message="Update interrupted.",
    data={"incomplete": True, "update_interrupted": True},
)


def _config(tmp_path, **record):
    install = tmp_path / "games" / "g"
    install.mkdir(parents=True)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("g", backend="direct-dna", title="G", install_dir=str(install),
                    owned_trees=["install_dir"])
    cfg.profiles["g"]["removal_pending"] = {"install_dir": str(install), **record}
    cfg.save()
    return cfg, install


def _run(cfg, operation, *, adapter="cli", error=None):
    backend = SimpleNamespace(ctx=SimpleNamespace(config=cfg, name="g", profile=cfg.profiles["g"]))
    with operation_policy.preflight(operation, backend, name="g", adapter=adapter):
        if error is not None:
            raise error


@pytest.fixture(autouse=True)
def _no_space_check(monkeypatch):
    monkeypatch.setattr(operation_policy.diskspace, "install_space", lambda *_a: None)
    monkeypatch.setattr(operation_policy, "reserve_install_space", lambda *_a: None)
    monkeypatch.setattr(operation_policy, "retry_runtime", lambda *_a, **_k: False)


@pytest.mark.parametrize("adapter", ["cli", "gui"])
@pytest.mark.parametrize("operation", ["install", "update", "repair"])
def test_a_finished_install_ends_the_record(tmp_path, operation, adapter):
    cfg, _install = _config(tmp_path)
    _run(cfg, operation, adapter=adapter)
    assert "removal_pending" not in cfg.profiles["g"]
    assert "removal_pending" not in Config.load(cfg.path).profiles["g"]


def test_a_failed_install_keeps_the_record(tmp_path):
    cfg, install = _config(tmp_path)
    with pytest.raises(BackendError):
        _run(cfg, "install", error=BackendError("offline"))
    assert pending.removal_leftovers(cfg.profiles["g"]) == [str(install)]


def test_other_work_keeps_the_record(tmp_path):
    cfg, install = _config(tmp_path)
    for operation in ("status", "verify", "launch"):
        _run(cfg, operation)
    assert pending.removal_leftovers(cfg.profiles["g"]) == [str(install)]


def test_a_folder_the_game_no_longer_uses_stays_recorded(tmp_path):
    cfg, _install = _config(tmp_path)
    old = tmp_path / "old"
    old.mkdir()
    cfg.profiles["g"]["removal_pending"] = {"install_dir": str(old)}
    cfg.save()
    _run(cfg, "install")
    assert pending.removal_leftovers(cfg.profiles["g"]) == [str(old)]


def test_settings_that_cannot_be_saved_do_not_fail_the_install(tmp_path, monkeypatch):
    cfg, _install = _config(tmp_path)

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cfg, "save", full)
    _run(cfg, "install")


def test_uninstall_checks_the_drive_again_after_a_reinstall(tmp_path):
    cfg, install = _config(tmp_path)
    cfg.profiles["g"]["installed_paths"] = {"install_dir": str(install)}
    cfg.save()
    _run(cfg, "install")
    install.rmdir()  # the drive is gone
    result = removal.remove_game(cfg, "g", delete_trees=["install_dir"])
    assert result.refused
    assert "g" in cfg.profiles


def test_status_does_not_call_an_interrupted_update_an_uninstall():
    assert pending.shows_unfinished_removal(Status(state="not_installed"))
    assert not pending.shows_unfinished_removal(INTERRUPTED)
    assert not pending.shows_unfinished_removal(Status(state="installed"))


def test_the_page_does_not_call_an_interrupted_update_an_uninstall(tmp_path):
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    from nadare.gui.game_view import GameView

    app = widgets.QApplication.instance() or widgets.QApplication([])
    view = GameView()
    try:
        view.set_profile("g", {"title": "G"})
        view.set_unfinished_removal([str(tmp_path)])
        view.set_status(INTERRUPTED)
        assert "Uninstall did not finish" not in view.detail_label.text()
    finally:
        view.deleteLater()
        app.processEvents()
