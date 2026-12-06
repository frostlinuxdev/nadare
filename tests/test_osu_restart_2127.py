# SPDX-License-Identifier: GPL-3.0-or-later
"""osu!(lazer) stays tracked when its own updater restarts it, in and out of the Flatpak (#2127).

The updater (Velopack) replaces the AppImage, ends the process Nadare started and starts the
new version itself, printing ``Restart: true`` on the way. Inside the Flatpak the restarted
game is a host process the sandbox's /proc cannot see, so Nadare lists the host's processes
through ``flatpak-spawn --host``. A program osu! opens (a browser for a link) inherits its
``APPIMAGE`` and must never read as the game, or Stop would close it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import native, wine
from nadare.core import backends, sandbox
from nadare.core.events import Cancelled


def _make_osu(tmp_path: Path):
    ctx = make_context(tmp_path, "native-osu", {"install_dir": str(tmp_path / "game" / "install")})
    osu = backends.get("native-osu")(ctx)
    path = osu.appimage()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!fake\n")
    path.chmod(0o755)
    return osu


def _proc_entry(root: Path, pid: int, argv: list[str], env: dict[str, str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")
    (entry / "environ").write_bytes(
        b"".join(f"{key}={value}".encode() + b"\0" for key, value in env.items())
    )


@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    root.mkdir()
    real_scan = wine.scan_pids
    monkeypatch.setattr(wine, "_own_pid", lambda: -1)
    scan = lambda query: real_scan(query, proc_root=root)  # noqa: E731
    monkeypatch.setattr(wine, "scan_pids", scan)
    monkeypatch.setattr(native, "scan_pids", scan)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    return root


@pytest.fixture
def clock(monkeypatch):
    """A fake clock: _sleep advances it, so wait loops run instantly."""
    now = {"t": 0.0, "sleeps": 0}

    def sleep(seconds):
        now["t"] += seconds
        now["sleeps"] += 1

    monkeypatch.setattr(native, "_sleep", sleep)
    monkeypatch.setattr(native, "_monotonic", lambda: now["t"])
    return now


# ---- who is the game -------------------------------------------------------------------
def test_a_program_osu_opens_is_not_the_game(tmp_path, fake_proc, monkeypatch):
    """A browser started from osu! carries its APPIMAGE; it is not osu!, and Stop spares it."""
    osu = _make_osu(tmp_path)
    ours = str(osu.appimage())
    _proc_entry(
        fake_proc, 30, ["/usr/lib/firefox/firefox", "https://osu.ppy.sh"], {"APPIMAGE": ours}
    )
    _proc_entry(fake_proc, 31, ["/tmp/.mount_osuX/usr/bin/UpdateNix"], {"APPIMAGE": ours})
    assert osu.game_pids()() == []
    _proc_entry(fake_proc, 32, ["/tmp/.mount_osuX/usr/bin/osu!"], {"APPIMAGE": ours})
    stopped: list[list[int]] = []
    monkeypatch.setattr(native, "stop_pids", lambda pids: stopped.append(list(pids)))
    osu.stop()
    assert stopped == [[32]]


# ---- inside the Flatpak: the host's processes ------------------------------------------
def _host_listing(lines: list[str], seen: dict):
    def run(argv, **kwargs):
        seen.setdefault("argv", list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="".join(lines), stderr="")

    return run


def test_flatpak_finds_osu_among_the_hosts_processes(tmp_path, monkeypatch):
    osu = _make_osu(tmp_path)
    ours = str(osu.appimage())
    seen: dict = {}
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(
        native,
        "_host_run",
        _host_listing(
            ["4242\tosu!\t\n", "4300\t/usr/lib/firefox/firefox\thttps://osu.ppy.sh\t\n", "junk\n"],
            seen,
        ),
    )
    assert osu.game_pids()() == [4242]
    argv = seen["argv"]
    assert argv[:4] == ["flatpak-spawn", "--host", "sh", "-c"]
    # The AppImage path goes in as an argument, never pasted into the shell script.
    assert ours in argv[5:]
    assert ours not in argv[4]


def test_flatpak_status_and_stop_use_the_host(tmp_path, monkeypatch):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(native, "_host_run", _host_listing(["4242\tosu!\t\n"], {}))
    monkeypatch.setattr(native, "_read_appimage_version", lambda *a: "2026.1117.0-lazer")
    assert osu.status().state == "running"
    signalled: list[list[int]] = []
    monkeypatch.setattr(native, "host_stop", lambda pids: signalled.append(list(pids)))
    monkeypatch.setattr(native, "stop_pids", lambda pids: pytest.fail("host pids via os.kill"))
    osu.stop()
    assert signalled == [[4242]]


def test_a_failed_host_listing_finds_nothing(tmp_path, monkeypatch):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)

    def broken(argv, **kwargs):
        raise OSError("no flatpak-spawn")

    monkeypatch.setattr(native, "_host_run", broken)
    assert osu.game_pids()() == []


# ---- the launch follows a restart ------------------------------------------------------
def _stream_saying(*lines: str, code: int = 0):
    def stream(argv, env, *, on_line, **kwargs):
        for line in lines:
            on_line(line)
        return code

    return stream


def _pids_sequence(monkeypatch, osu, sequence: list[list[int]]):
    calls = {"n": 0}

    def pids():
        index = min(calls["n"], len(sequence) - 1)
        calls["n"] += 1
        return sequence[index]

    monkeypatch.setattr(osu, "_pids", pids)
    return calls


def test_launch_waits_for_the_game_its_updater_restarts(tmp_path, monkeypatch, clock):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "stream", _stream_saying("[INFO]     Restart: true"))
    # Gone while the updater swaps the file, then the new version runs, then the player quits.
    calls = _pids_sequence(monkeypatch, osu, [[], [], [77], [77], [77], [], []])
    assert osu.launch() == 0
    assert calls["n"] == 7


def test_launch_returns_at_once_when_the_player_quits(tmp_path, monkeypatch, clock):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "stream", _stream_saying("osu! closing"))
    _pids_sequence(monkeypatch, osu, [[]])
    assert osu.launch() == 0
    assert clock["sleeps"] == 0


def test_a_restart_that_never_comes_back_ends_the_launch(tmp_path, monkeypatch, clock):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "stream", _stream_saying("Restart: true"))
    _pids_sequence(monkeypatch, osu, [[]])
    assert osu.launch() == 0
    assert clock["t"] >= native.RESTART_APPEAR_TIMEOUT


def test_stop_ends_the_wait_for_a_restarted_game(tmp_path, monkeypatch, clock):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "stream", _stream_saying("Restart: true"))
    calls = _pids_sequence(monkeypatch, osu, [[77]])
    real_sleep = native._sleep

    def sleep_then_cancel(seconds):
        real_sleep(seconds)
        if calls["n"] >= 3:
            osu.ctx.cancel.cancel()

    monkeypatch.setattr(native, "_sleep", sleep_then_cancel)
    with pytest.raises(Cancelled):
        osu.launch()


def test_a_failed_start_is_not_waited_on(tmp_path, monkeypatch, clock):
    osu = _make_osu(tmp_path)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(native, "stream", _stream_saying("Restart: true", code=143))
    calls = _pids_sequence(monkeypatch, osu, [[77]])
    assert osu.launch() == 143
    assert calls["n"] == 0
