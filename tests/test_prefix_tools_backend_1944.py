# SPDX-License-Identifier: GPL-3.0-or-later
"""#1944: the fixed list of Windows tools a Wine/Proton backend may start in its prefix."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends.arknights import ArknightsBackend
from nadare.backends.wine import WineBackend
from nadare.core import prefixtools as prefix_tools
from nadare.core import process
from nadare.core.backends import BackendError


def _ark(tmp_path) -> ArknightsBackend:
    return ArknightsBackend(make_context(tmp_path, "arknights-yostar"))


def _capture(backend, monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv):
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(backend, "_run_in_prefix", run)
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(process, "launch_blocked", lambda name: False)
    return calls


@pytest.mark.parametrize(
    ("name", "argv"),
    [
        ("winecfg", ["winecfg"]),
        ("regedit", ["regedit"]),
        ("cmd", ["wineconsole", "cmd"]),
        ("control", ["control"]),
    ],
)
def test_a_wine_game_runs_each_listed_tool_with_the_helper_path(
    tmp_path, monkeypatch, name, argv
):
    backend = _ark(tmp_path)
    calls = _capture(backend, monkeypatch)

    assert backend.run_prefix_tool(name) == 0
    assert calls == [argv]


@pytest.mark.parametrize("name", ["sh", "winecfg --help", "winecfg; id", "../winecfg", ""])
def test_a_name_outside_the_list_starts_nothing(tmp_path, monkeypatch, name):
    backend = _ark(tmp_path)
    calls = _capture(backend, monkeypatch)

    with pytest.raises(BackendError):
        backend.run_prefix_tool(name)
    assert calls == []


def test_the_allow_list_names_every_tool_and_nothing_else():
    assert set(prefix_tools.PREFIX_TOOLS) == {"winecfg", "regedit", "cmd", "control"}


def test_it_refuses_while_the_game_runs(tmp_path, monkeypatch):
    backend = _ark(tmp_path)
    calls = _capture(backend, monkeypatch)
    monkeypatch.setattr(backend, "_game_running", lambda: True)

    with pytest.raises(BackendError) as exc:
        backend.run_prefix_tool("winecfg")
    assert "Stop the game" in exc.value.message
    assert calls == []


def test_it_refuses_while_an_install_or_update_holds_the_game(tmp_path, monkeypatch):
    backend = _ark(tmp_path)
    calls = _capture(backend, monkeypatch)
    monkeypatch.setattr(process, "launch_blocked", lambda name: name == "test")

    with pytest.raises(BackendError) as exc:
        backend.run_prefix_tool("winecfg")
    assert "installing, updating" in exc.value.message
    assert calls == []


def test_a_predownload_does_not_block_the_tools(tmp_path, monkeypatch):
    """A predownload only fills the cache, so it blocks no start (the launch rule)."""
    backend = _ark(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(backend, "_run_in_prefix", lambda argv: calls.append(list(argv)) or 0)
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(process, "operation_in_progress", lambda name: True)
    monkeypatch.setattr(process, "predownload_in_progress", lambda name: True)

    assert backend.run_prefix_tool("winecfg") == 0
    assert calls == [["winecfg"]]


def test_a_hand_added_wine_game_can_open_the_tools_too(tmp_path, monkeypatch):
    backend = WineBackend(make_context(tmp_path, "wine", {"exe_name": "game.exe"}))
    calls: list[list[str]] = []
    monkeypatch.setattr(backend, "_run_in_prefix", lambda argv: calls.append(list(argv)) or 0)
    monkeypatch.setattr("nadare.backends.wine.scan_pids", lambda *a, **k: [])
    monkeypatch.setattr(process, "launch_blocked", lambda name: False)

    assert backend.run_prefix_tool("regedit") == 0
    assert calls == [["regedit"]]


def test_a_hand_added_wine_game_refuses_while_its_game_runs(tmp_path, monkeypatch):
    backend = WineBackend(make_context(tmp_path, "wine", {"exe_name": "game.exe"}))
    calls: list[list[str]] = []
    monkeypatch.setattr(backend, "_run_in_prefix", lambda argv: calls.append(list(argv)) or 0)
    monkeypatch.setattr("nadare.backends.wine.scan_pids", lambda *a, **k: [4242])
    monkeypatch.setattr(process, "launch_blocked", lambda name: False)

    with pytest.raises(BackendError) as exc:
        backend.run_prefix_tool("winecfg")
    assert "Stop the game" in exc.value.message
    assert calls == []
