# SPDX-License-Identifier: GPL-3.0-or-later
"""Inside Nadare's Flatpak, Steam lives in the host's process namespace (#2019).

The sandbox's ``/proc`` shows only its own processes, so a Steam client running on the host looked
closed: Nadare would edit ``config.vdf`` under a live client, never offer the H.264/prefix steps,
and start ``steam -shutdown`` where no ``steam`` exists. Asking the host through
``flatpak-spawn --host ps`` fixes the check; a listing that fails counts as "Steam may be running",
which makes writers refuse instead of guessing. Every ``run`` here is a fake; no Steam, flatpak or
``flatpak-spawn`` is ever started.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from nadare.core import sandbox, steamfix, steamglue, steamtools

PS_ARGV = [
    "flatpak-spawn",
    "--host",
    "ps",
    "-ww",
    "-U",
    str(os.getuid()),
    "-o",
    "pid=,comm=,args=",
]


class _Result:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Raises:
    """A ``run`` that fails the way spawning ``flatpak-spawn`` can."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def __call__(self, argv, **_kwargs):
        raise self.exc


def _listing(lines: list[str], record: list[list[str]] | None = None) -> object:
    def run(argv, **_kwargs):
        if record is not None:
            record.append(list(argv))
        return _Result(0, "\n".join(lines) + ("\n" if lines else ""))

    return run


def _failing(*, rc: int = 1) -> object:
    def run(_argv, **_kwargs):
        return _Result(rc, "")

    return run


def _proc_pid(proc: Path, pid: int, argv: list[str]) -> None:
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


@pytest.fixture
def flatpak(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)


@pytest.fixture
def native(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)


# ---- the Steam client gate --------------------------------------------------------------
def test_in_the_flatpak_a_host_steam_counts_as_running(flatpak):
    asked: list[list[str]] = []
    run = _listing(
        [
            "4242 steam /usr/bin/steam -silent",
            "4243 steamwebhelper steamwebhelper --type=x",
            "4244 steam",  # only ``comm`` says what it is
        ],
        asked,
    )
    assert steamtools.steam_running(run=run) is True
    assert steamtools.steam_pids(run=run) == [4242, 4243, 4244]
    assert asked[0] == PS_ARGV


def test_in_the_flatpak_a_host_without_steam_is_closed(flatpak):
    run = _listing(["4242 bash -bash", "4243 reaper reaper SteamLaunch AppId=5019180"])
    assert steamtools.steam_running(run=run) is False
    assert steamtools.steam_pids(run=run) == []


@pytest.mark.parametrize(
    "run",
    [
        _failing(rc=1),
        _Raises(OSError("no flatpak-spawn")),
        _Raises(subprocess.TimeoutExpired(["ps"], 10)),
    ],
    ids=["non-zero-rc", "oserror", "timeout"],
)
def test_in_the_flatpak_a_failed_host_listing_counts_as_running(flatpak, run):
    assert steamtools.steam_running(run=run) is True
    assert steamtools.steam_pids(run=run) == []


def test_outside_the_flatpak_proc_is_read_as_before(native, tmp_path):
    proc = tmp_path / "proc"
    _proc_pid(proc, 100, ["/usr/bin/steam", "-silent"])

    def never_run(*_args, **_kwargs):  # a host listing outside the Flatpak is a bug
        raise AssertionError("/proc is read directly outside the Flatpak")

    assert steamtools.steam_running(proc_root=proc, run=never_run) is True
    assert steamtools.steam_pids(proc_root=proc, run=never_run) == [100]


# ---- the prefix fixer's running gate ----------------------------------------------------
def test_running_blockers_sees_a_host_game_process(flatpak):
    run = _listing(
        ["555 reaper reaper SteamLaunch AppId=5019180", "556 bash -bash"],
    )
    hits = steamfix.running_blockers("5019180", Path("/pfx"), run=run)
    assert [(hit.pid, hit.what) for hit in hits] == [(555, "game")]


def test_running_blockers_ignores_another_game_on_the_host(flatpak):
    run = _listing(["555 reaper reaper SteamLaunch AppId=3347400"])
    assert steamfix.running_blockers("5019180", Path("/pfx"), run=run) == []


def test_running_blockers_without_a_host_listing_refuses(flatpak):
    hits = steamfix.running_blockers("5019180", Path("/pfx"), run=_failing(rc=1))
    assert hits, "an unknown listing must never look like 'nothing is running'"
    message = steamfix._blockers_message(hits)
    assert "could not" in message.lower()


# ---- starting Steam's commands ----------------------------------------------------------
class _Proc:
    def __init__(self, argv, **_kwargs) -> None:
        self.argv = list(argv)

    def wait(self, timeout=None):
        return 0


def _capture_popen(monkeypatch) -> list[list[str]]:
    started: list[list[str]] = []

    def popen(argv, **_kwargs):
        started.append(list(argv))
        return _Proc(argv)

    monkeypatch.setattr(steamglue.subprocess, "Popen", popen)
    return started


def test_steamglue_run_wraps_for_the_host_in_the_flatpak(flatpak, monkeypatch):
    started = _capture_popen(monkeypatch)
    assert steamglue.run(["steam", "-shutdown"]) == 0
    assert started == [["flatpak-spawn", "--host", "steam", "-shutdown"]]


def test_steamglue_run_does_not_wrap_outside_the_flatpak(native, monkeypatch):
    started = _capture_popen(monkeypatch)
    assert steamglue.run(["steam", "steam://unlockh264/"]) == 0
    assert started == [["steam", "steam://unlockh264/"]]
