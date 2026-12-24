# SPDX-License-Identifier: GPL-3.0-or-later
"""Saving the settings does not look into the folders of games that did not change.

A game can be on a drive that sleeps or on a network share that is gone: every look there
blocks the window, also while another game is used.
"""

from __future__ import annotations

import pytest

from nadare.core import location
from nadare.core.config import Config


@pytest.fixture
def config(tmp_path):
    config = Config.load(tmp_path / "config.json")
    for name in ("one", "two"):
        folder = tmp_path / name
        (folder / "install").mkdir(parents=True)
        config.profiles[name] = {
            "backend": "direct-wuwa",
            "install_dir": str(folder / "install"),
            "prefix": str(folder / "prefix"),
        }
    return config


@pytest.fixture
def built(monkeypatch):
    names: list[str] = []
    real = location.build_record

    def counted(profile, name):
        names.append(name)
        return real(profile, name)

    monkeypatch.setattr(location, "build_record", counted)
    return names


def test_only_a_changed_game_is_looked_at_again(config, built):
    config.save()
    assert sorted(built) == ["one", "two"]
    built.clear()
    config.data["theme"] = "dark"
    config.save()
    assert built == []
    config.profiles["two"]["title"] = "Two"
    config.save()
    assert built == ["two"]


def test_a_damaged_or_missing_record_is_built_again(config, built):
    config.save()
    built.clear()
    config.profiles["one"][location.RECORD_KEY] = {"folder": 3}
    del config.profiles["two"][location.RECORD_KEY]
    config.save()
    assert sorted(built) == ["one", "two"]
    assert all(location.record_is_current(p) for p in config.profiles.values())


def test_a_record_that_could_not_be_built_is_tried_again(config, monkeypatch):
    def unreadable(profile, name):
        raise OSError("drive is asleep")

    with monkeypatch.context() as m:
        m.setattr(location, "build_record", unreadable)
        config.save()
    config.save()
    assert all(location.record_is_current(p) for p in config.profiles.values())


def test_a_restart_looks_at_every_game_once(config, built):
    config.save()
    built.clear()
    Config.load(config.path).save()
    assert sorted(built) == ["one", "two"]
