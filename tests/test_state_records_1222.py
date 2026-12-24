# SPDX-License-Identifier: GPL-3.0-or-later
"""Records in the state folder: they follow a move to the Flatpak (#2652), and a damaged time
played is kept aside instead of being replaced by zero (#2653)."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from nadare.core import flatpakmove, paths, playtime
from nadare.core.config import Config


def _flatpak(argv, **_kwargs):
    code = 0 if argv[1:2] in (["info"], ["ps"]) else 1
    return subprocess.CompletedProcess(argv, code, "", "")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key, rel in (("DATA", ".local/share"), ("CONFIG", ".config"),
                     ("STATE", ".local/state"), ("CACHE", ".cache")):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(home / rel))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(flatpakmove, "_running_games", lambda *a, **k: [])
    return home


def _world() -> Config:
    paths.data_dir().mkdir(parents=True)
    (paths.data_dir() / "x").write_text("x", encoding="utf-8")
    config = Config.load(paths.config_file())
    config.add_profile("wuwa", backend="direct-wuwa", title="WuWa")
    config.save()
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1100.0)
    state = paths.state_dir()
    (state / "steam-undo.json").write_text('{"1": []}', encoding="utf-8")
    (state / "safety").mkdir()
    (state / "safety" / "results.json").write_text('{"profiles": {}}', encoding="utf-8")
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    (paths.logs_dir() / "nadare.log").write_text("line\n", encoding="utf-8")
    return config


def _new_state(home):
    return flatpakmove.logs_target(home).parent


def _check(home):
    new = _new_state(home)
    assert json.loads((new / "playtime" / "wuwa.json").read_text())["total"] == 100.0
    assert (new / "steam-undo.json").read_text() == '{"1": []}'
    assert (new / "safety" / "results.json").read_text() == '{"profiles": {}}'
    assert (new / "nadare.log").exists() or (new / "logs" / "nadare.log").exists()
    assert not (new / "playtime" / ".lock").exists()


def test_the_records_follow_the_games_into_the_flatpak(home):
    flatpakmove.move(_world(), home=home, run=_flatpak)
    _check(home)


@pytest.mark.parametrize("step", ["data", "logs", "config"])
def test_a_finished_interrupted_move_brings_the_records_too(home, monkeypatch, step):
    class Died(BaseException):
        pass

    real = flatpakmove._step

    def stepper(name, action):
        real(name, action)
        if name == step:
            raise Died

    config = _world()
    with monkeypatch.context() as m:
        m.setattr(flatpakmove, "_step", stepper)
        with pytest.raises(Died):
            flatpakmove.move(config, home=home, run=_flatpak)
    flatpakmove.finish_interrupted(home=home)
    _check(home)


def test_a_record_the_flatpak_already_has_is_kept(home):
    config = _world()
    own = _new_state(home) / "playtime" / "wuwa.json"
    own.parent.mkdir(parents=True)
    own.write_text('{"total": 7.0, "sessions": []}', encoding="utf-8")
    flatpakmove.move(config, home=home, run=_flatpak)
    assert json.loads(own.read_text())["total"] == 7.0


def test_a_linked_record_is_not_followed(home, tmp_path):
    config = _world()
    secret = tmp_path / "secret"
    secret.write_text("secret", encoding="utf-8")
    link = paths.state_dir() / "playtime" / "evil.json"
    link.symlink_to(secret)
    flatpakmove.move(config, home=home, run=_flatpak)
    assert not (_new_state(home) / "playtime" / "evil.json").exists()


def _file(name="wuwa"):
    return paths.state_dir() / "playtime" / f"{name}.json"


@pytest.mark.parametrize("damage", [b'{"total": 99', b"[]", b"\xff\xfe", b""])
def test_a_damaged_file_is_kept_aside(damage):
    _file().parent.mkdir(parents=True, exist_ok=True)
    _file().write_bytes(damage)
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1010.0)
    [kept] = _file().parent.glob("wuwa.json.corrupt-*")
    assert kept.read_bytes() == damage
    assert playtime.total("wuwa") == 10.0


def test_reading_the_total_moves_nothing():
    _file().parent.mkdir(parents=True, exist_ok=True)
    _file().write_bytes(b"{")
    assert playtime.total("wuwa") == 0.0
    assert _file().read_bytes() == b"{"


def test_a_file_that_cannot_be_read_now_is_not_replaced(monkeypatch):
    playtime.start("wuwa", now=1000.0)
    playtime.end("wuwa", now=1100.0)
    playtime.start("other", now=1000.0)
    with monkeypatch.context() as m:
        real = type(_file()).read_text

        def broken(self, *args, **kwargs):
            if self.name == "wuwa.json":
                raise OSError(5, "Input/output error")
            return real(self, *args, **kwargs)

        m.setattr(type(_file()), "read_text", broken)
        playtime.observe("wuwa", False, True, now=2000.0)
        with playtime.session("wuwa"):
            pass
        assert playtime.total("wuwa") == 0.0
        assert playtime.recover(now=9000.0) == ["other"]
    assert playtime.total("wuwa") == 100.0
    assert os.listdir(_file().parent).count("wuwa.json") == 1
