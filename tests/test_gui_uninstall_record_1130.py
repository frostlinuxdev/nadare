# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""GUI Uninstall records what it is deleting before it starts (audit 11-30, #2010).

The CLI saved ``removal_pending`` before the first delete, so an Uninstall cut short by a crash
or power loss showed as unfinished and could be finished later. The GUI worker runs with
``save=False`` and never wrote it: a half-deleted game looked installed and nothing said so.
"""

from __future__ import annotations

import json

from _gui_smoke_helpers import (  # noqa: F401 - helpers and pytest fixtures, found by name
    _collect_garbage_between_tests,
    _empty_config,
    _wait_for,
    qapp,
)

from nadare.core import removal
from nadare.gui.main_window import MainWindow


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    install = tmp_path / "games" / "g"
    install.mkdir(parents=True)
    (install / "game.exe").write_text("x")
    cfg = _empty_config(tmp_path)
    cfg.add_profile(
        "g", backend="wine", title="G", install_dir=str(install), owned_trees=["install_dir"]
    )
    cfg.save()
    return cfg, install


def _saved_profile(tmp_path, name):
    return json.loads((tmp_path / "config.json").read_text())["profiles"].get(name)


def test_the_gui_records_the_folders_before_the_first_delete(tmp_path, qapp, monkeypatch):
    cfg, install = _setup(tmp_path, monkeypatch)
    seen = []
    real = removal._rmtree_safely

    def watching(path, *args, **kwargs):
        seen.append((_saved_profile(tmp_path, "g") or {}).get("removal_pending"))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(removal, "_rmtree_safely", watching)
    window = MainWindow(cfg)
    try:
        window._remove_game("g", False, ["install_dir"])
        assert _wait_for(qapp, lambda: "g" not in cfg.profiles)
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert seen == [{"install_dir": str(install)}]
    assert not install.exists()
    assert _saved_profile(tmp_path, "g") is None


def test_a_refused_uninstall_leaves_no_record(tmp_path, qapp, monkeypatch):
    """The game started meanwhile: nothing was deleted, so nothing may say it is unfinished."""
    cfg, install = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(removal, "_running_problem", lambda *_a, **_k: "G is running")
    monkeypatch.setattr("nadare.gui.main_window.QMessageBox.warning", lambda *a, **k: None)
    window = MainWindow(cfg)
    try:
        window._remove_game("g", False, ["install_dir"])
        assert _wait_for(qapp, lambda: "g" not in window._busy)
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert install.exists()
    assert "removal_pending" not in cfg.profiles["g"]
    assert "removal_pending" not in _saved_profile(tmp_path, "g")


def test_keeping_the_files_records_nothing(tmp_path, qapp, monkeypatch):
    cfg, install = _setup(tmp_path, monkeypatch)
    seen = []
    real_save = type(cfg).save

    def watching_save(self, *args, **kwargs):
        seen.append(json.loads(json.dumps(self.profiles.get("g", {}).get("removal_pending"))))
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(type(cfg), "save", watching_save)
    window = MainWindow(cfg)
    try:
        window._remove_game("g", False)
        assert _wait_for(qapp, lambda: "g" not in cfg.profiles)
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert install.exists()
    assert all(value is None for value in seen)


def test_the_cli_path_records_the_folders_before_the_first_delete(tmp_path, monkeypatch):
    """``record_pending`` is shared: the CLI call shape must still save the record first."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    install = tmp_path / "games" / "g"
    install.mkdir(parents=True)
    (install / "game.exe").write_text("x")
    cfg = _empty_config(tmp_path)
    cfg.add_profile(
        "g", backend="wine", title="G", install_dir=str(install), owned_trees=["install_dir"]
    )
    cfg.save()
    seen = []
    real = removal._rmtree_safely

    def watching(path, *args, **kwargs):
        seen.append((_saved_profile(tmp_path, "g") or {}).get("removal_pending"))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(removal, "_rmtree_safely", watching)
    removal.remove_game(cfg, "g", delete_trees=["install_dir"])
    assert seen == [{"install_dir": str(install)}]
    assert not install.exists()
    assert _saved_profile(tmp_path, "g") is None


def test_a_failed_preflight_save_leaves_no_record_in_memory(tmp_path, qapp, monkeypatch):
    """The disk was full: nothing starts, and memory must not claim an Uninstall is under way."""
    cfg, install = _setup(tmp_path, monkeypatch)

    def failing_save(self, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("nadare.gui.main_window.QMessageBox.critical", lambda *a, **k: None)
    window = MainWindow(cfg)
    try:
        monkeypatch.setattr(type(cfg), "save", failing_save)
        window._remove_game("g", False, ["install_dir"])
        qapp.processEvents()
        assert "g" not in window._busy
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
    assert install.exists()
    assert "removal_pending" not in cfg.profiles["g"]
