# SPDX-License-Identifier: GPL-3.0-or-later
"""Playing starts with the game, and the wait message tells only what is true (#2163).

A launch reported ``game_running`` as soon as the umu wrapper started, because the wrapper
carries the game's path in its arguments (CZN) or the game's prefix in its environment
(Wine games). The wait line also blamed a Steam Linux Runtime download on every launch, even
when umu had just said the runtime was up to date.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import winegame
from nadare.backends.czn.backend import SHIELD_NAME, CznBackend
from nadare.backends.czn.backend_parts import launching as czn_launching
from nadare.backends.czn.backend_parts import streaming
from nadare.backends.direct import BrownDust2Backend
from nadare.backends.wine import _query_matches
from nadare.backends.winegame_parts import launching as wg_launching
from nadare.core import launchwait, umu
from nadare.core.events import Event

HINT = "the first launch through umu downloads the Steam Linux Runtime"


# ---- the wait message -------------------------------------------------------------------


def test_wait_says_only_the_time_by_default():
    wait = launchwait.LaunchWait(now=0.0)
    assert wait.message("Starting the game", 33.0) == "Starting the game… 33 s"


def test_runtime_up_to_date_gives_no_hint():
    wait = launchwait.LaunchWait(now=0.0)
    wait.feed("INFO: steamrt4 is up to date", 2.0)
    assert HINT not in wait.message("Starting the game", 33.0)


@pytest.mark.parametrize(
    "line",
    [
        "INFO: Downloading steamrt4 (latest), please wait...",
        "Downloading SteamLinuxRuntime_4.tar.xz",
    ],
)
def test_umu_downloading_the_runtime_gives_the_hint(line):
    wait = launchwait.LaunchWait(now=0.0)
    wait.feed(line, 2.0)
    assert wait.message("Starting the game", 33.0) == (
        f"Starting the game… 33 s ({HINT} and can take a few minutes)"
    )


def test_missing_runtime_folder_gives_the_hint_until_umu_says_it_is_there():
    wait = launchwait.LaunchWait(now=0.0)
    emitted: list[Event] = []
    tapped = wait.tap(emitted.append)
    tapped(Event("step", umu.FIRST_RUNTIME_NOTE))
    assert [event.message for event in emitted] == [umu.FIRST_RUNTIME_NOTE]
    assert HINT in wait.message("Starting the game", 15.0)
    wait.feed("INFO: steamrt4 is up to date", 20.0)
    assert HINT not in wait.message("Starting the game", 30.0)


def test_downloading_proton_is_not_the_runtime():
    wait = launchwait.LaunchWait(now=0.0)
    wait.feed("INFO: Downloading GE-Proton10-25.tar.gz", 1.0)
    assert HINT not in wait.message("Starting the game", 15.0)


def test_silent_wine_after_a_minute_points_at_the_logs():
    wait = launchwait.LaunchWait(now=0.0)
    wait.feed("INFO: steamrt4 is up to date", 5.0)
    assert wait.message("Starting the game", 64.0) == "Starting the game… 64 s"
    assert wait.message("Starting the game", 65.0) == (
        "Wine has printed nothing for 60 s; if no window appears, open the logs"
    )


# ---- CZN: the umu wrapper is not the game ---------------------------------------------


def _win(path) -> str:
    return "Z:" + str(path).replace("/", "\\")


def _fake_proc(root, pid: int, argv: list[str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")


def _czn(tmp_path, monkeypatch, procs: list[list[str]]):
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    events: list[Event] = []
    backend.ctx.emit = events.append
    root = tmp_path / "proc"
    root.mkdir()
    for pid, argv in enumerate(procs, start=100):
        _fake_proc(root, pid, argv)
    monkeypatch.setattr(czn_launching, "PROC_ROOT", root)
    return backend, events


def _fake_child(monkeypatch, outputs: dict[int, bytes], *, step: float, ticks: int):
    """A child that prints ``outputs[tick]`` at that tick and is silent otherwise; the clock
    moves ``step`` seconds per poll."""
    pipe = SimpleNamespace(fileno=lambda: 42, close=lambda: None)
    monkeypatch.setattr(
        streaming.subprocess,
        "Popen",
        lambda *a, **kw: SimpleNamespace(stdout=pipe, poll=lambda: None, wait=lambda: 0),
    )
    tick = [0]
    # The patches are process-wide: only this test's thread drives the fake clock, so a
    # thread left over from another test cannot use up ticks (CI flake, #2163).
    owner = threading.get_ident()
    real_select, real_monotonic = streaming.select.select, streaming.time.monotonic

    def select(*args):
        if threading.get_ident() != owner:
            return real_select(*args)
        tick[0] += 1
        if tick[0] > ticks:
            raise ValueError("finished")
        return ([42] if tick[0] in outputs else []), [], []

    def monotonic():
        return tick[0] * step if threading.get_ident() == owner else real_monotonic()

    monkeypatch.setattr(streaming.select, "select", select)
    monkeypatch.setattr(streaming.os, "read", lambda fd, size: outputs[tick[0]])
    monkeypatch.setattr(streaming.time, "monotonic", monotonic)


def test_czn_umu_without_a_game_process_is_not_running(tmp_path, monkeypatch):
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    bin_dir = backend.game_dir() / "bin"
    umu_argv = [
        "/usr/bin/umu-run",
        "Z:\\stub\\czn-stub.exe",
        "Z:\\run\\session.json",
        "--launch",
        _win(bin_dir / SHIELD_NAME),
        _win(backend.game_dir()),
    ]
    backend, events = _czn(tmp_path, monkeypatch, [umu_argv, ["python3", *umu_argv]])
    _fake_child(monkeypatch, {}, step=1.0, ticks=8)
    assert backend._stream(["umu-run"], {}, kill_game=True) == 0
    assert not [event for event in events if event.kind == "game_running"]


def test_czn_game_process_is_running_once(tmp_path, monkeypatch):
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    bin_dir = backend.game_dir() / "bin"
    umu_argv = ["/usr/bin/umu-run", "--launch", _win(bin_dir / SHIELD_NAME)]
    backend, events = _czn(tmp_path, monkeypatch, [umu_argv, [_win(bin_dir / "CZN.exe"), "-arg"]])
    _fake_child(monkeypatch, {}, step=1.0, ticks=8)
    assert backend._stream(["umu-run"], {}, kill_game=True) == 0
    assert sum(event.kind == "game_running" for event in events) == 1


def _beats(events: list[Event]) -> list[str]:
    return [
        event.message
        for event in events
        if event.kind == "log" and event.message.startswith(("Starting the game", "Wine has"))
    ]


def test_czn_beat_without_a_download_says_only_the_time(tmp_path, monkeypatch):
    backend, events = _czn(tmp_path, monkeypatch, [])
    _fake_child(monkeypatch, {1: b"INFO: steamrt4 is up to date\n"}, step=15.0, ticks=4)
    with backend._activity_label("Starting the game"):
        backend._stream(["umu-run"], {}, kill_game=True, beat_as_log=True)
    assert _beats(events) == [
        "Starting the game… 30 s",
        "Starting the game… 45 s",
        "Starting the game… 60 s",
    ]


def test_czn_beat_while_umu_downloads_names_the_runtime(tmp_path, monkeypatch):
    backend, events = _czn(tmp_path, monkeypatch, [])
    _fake_child(
        monkeypatch,
        {1: b"INFO: Downloading steamrt4 (latest), please wait...\n"},
        step=15.0,
        ticks=3,
    )
    with backend._activity_label("Starting the game"):
        backend._stream(["umu-run"], {}, kill_game=True, beat_as_log=True)
    assert _beats(events) == [
        f"Starting the game… {n} s ({HINT} and can take a few minutes)" for n in (30, 45)
    ]


def test_czn_beat_after_a_silent_minute_points_at_the_logs(tmp_path, monkeypatch):
    backend, events = _czn(tmp_path, monkeypatch, [])
    _fake_child(monkeypatch, {}, step=15.0, ticks=5)
    with backend._activity_label("Starting the game"):
        backend._stream(["umu-run"], {}, kill_game=True, beat_as_log=True)
    assert _beats(events) == [
        "Starting the game… 15 s",
        "Starting the game… 30 s",
        "Starting the game… 45 s",
        "Wine has printed nothing for 60 s; if no window appears, open the logs",
        "Wine has printed nothing for 75 s; if no window appears, open the logs",
    ]


def test_czn_beat_with_the_runtime_missing_names_the_runtime(tmp_path, monkeypatch):
    backend, events = _czn(tmp_path, monkeypatch, [])
    wait = launchwait.LaunchWait()
    wait.tap(events.append)(Event("step", umu.FIRST_RUNTIME_NOTE))
    _fake_child(monkeypatch, {}, step=15.0, ticks=2)
    with backend._activity_label("Starting the game"):
        backend._stream(["umu-run"], {}, kill_game=True, beat_as_log=True, wait=wait)
    assert _beats(events) == [
        f"Starting the game… 15 s ({HINT} and can take a few minutes)",
        f"Starting the game… 30 s ({HINT} and can take a few minutes)",
    ]


# ---- Wine games: a process in the prefix is not yet the game ---------------------------


@pytest.mark.parametrize("game_starts", [False, True])
def test_winegame_watch_ignores_umu_in_the_prefix(tmp_path, monkeypatch, game_starts):
    backend = BrownDust2Backend(make_context(tmp_path, BrownDust2Backend.kind))
    target = write_exe(backend.direct_target())
    monkeypatch.setattr(winegame.graphics, "vulkan_note", lambda: "")
    env = {
        "WINEPREFIX": str(backend.prefix() / "pfx"),
        "STEAM_COMPAT_DATA_PATH": str(backend.prefix()),
    }
    processes = [(["/usr/bin/umu-run", str(target)], env)]
    monkeypatch.setattr(
        wg_launching,
        "scan_pids",
        lambda query: [1] if any(_query_matches(query, a, e) for a, e in processes) else [],
    )
    events: list[Event] = []
    backend.ctx.emit = events.append

    class Polls:
        count = 0

        def wait(self, interval):
            self.count += 1
            if self.count == 3:
                assert not events, "umu alone made the game look running"
                if game_starts:
                    processes.append(([f"C:\\Games\\{target.name}"], env))
            return self.count > 5

    backend._watch_game_process(Polls(), threading.Event())
    assert [event.kind for event in events] == (["game_running"] if game_starts else [])
