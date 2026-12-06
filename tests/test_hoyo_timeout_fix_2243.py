# SPDX-License-Identifier: GPL-3.0-or-later
"""HoYo games on DW-Proton get the runner's built-in network timeout fix turned on (#2243).

DW-Proton's ws2_32 raises the game's curl timeout only when WINE_ENABLE_TIMEOUT_FIX is a
non-zero number; unset it is off. Without it HoYoProtect can fail to start (c0000355) on a
slow network.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import direct_games
from nadare.backends.wine import WineBackend
from nadare.core import umu
from nadare.core.backends import BackendError, get


@pytest.fixture(autouse=True)
def _no_runner_downloads(monkeypatch):
    def offline(self, rid, latest):
        raise BackendError("offline (no runner downloads in tests)")

    monkeypatch.setattr(WineBackend, "_download_runner", offline, raising=False)
    monkeypatch.delenv("WINE_ENABLE_TIMEOUT_FIX", raising=False)
    monkeypatch.setattr(umu, "resolve", lambda *a, **k: "/usr/bin/umu-run")
    monkeypatch.setattr(umu, "note_first_runtime", lambda emit: None)


def _runner(tmp_path, name):
    path = tmp_path / "runners" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "proton").write_text("#!/bin/sh\n")
    return path


def _env(tmp_path, kind, runner_name, extra_env=None):
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(_runner(tmp_path, runner_name))}
    if extra_env is not None:
        profile["extra_env"] = extra_env
    backend = get(kind)(make_context(tmp_path, kind, profile))
    lines: list[str] = []
    backend.info = lines.append
    _argv, env = backend._prefix_command(["game.exe"])
    return env, lines


@pytest.mark.parametrize(
    "kind", ["direct-genshin", "direct-hsr", "direct-zzz", "direct-hi3", "direct-petit-planet"]
)
def test_hoyo_games_on_dwproton_get_the_timeout_fix(tmp_path, kind):
    env, lines = _env(tmp_path, kind, "dwproton-11.0-17")
    assert env["WINE_ENABLE_TIMEOUT_FIX"] == "1"
    assert any("WINE_ENABLE_TIMEOUT_FIX" in line for line in lines)


def test_other_runners_do_not_get_it(tmp_path):
    env, _lines = _env(tmp_path, "direct-genshin", "GE-Proton10-25")
    assert "WINE_ENABLE_TIMEOUT_FIX" not in env


def test_other_games_do_not_get_it(tmp_path):
    env, _lines = _env(tmp_path, "direct-wuwa", "dwproton-11.0-17")
    assert "WINE_ENABLE_TIMEOUT_FIX" not in env


def test_the_profiles_environment_wins(tmp_path):
    env, _lines = _env(
        tmp_path, "direct-genshin", "dwproton-11.0-17", {"WINE_ENABLE_TIMEOUT_FIX": "0"}
    )
    assert env["WINE_ENABLE_TIMEOUT_FIX"] == "0"


def test_genshin_is_a_hoyo_kind():
    assert direct_games.GenshinBackend.kind == "direct-genshin"
