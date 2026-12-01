# SPDX-License-Identifier: GPL-3.0-or-later
"""#2054: torikushiii's patcher runs in the Sandbox with no network.

The patcher only rewrites game files from the data inside its own exe: it needs the game folder
and the prefix (its backups), nothing of the home folder and no network. It is sandboxed even
though Azur's own Sandbox switch is off by default (#2045 is about the game's downloader).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import azurpromilia
from nadare.core import gamesandbox


@pytest.fixture(autouse=True)
def _runner_ready(monkeypatch):
    """The runner is set up and Wine has ended (tested in test_b29_final_review)."""
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)


@pytest.fixture
def has_bwrap(monkeypatch):
    monkeypatch.setattr(gamesandbox.shutil, "which", lambda name, **_kw: "/usr/bin/bwrap")
    monkeypatch.setattr(gamesandbox, "works", lambda binary=gamesandbox.BINARY: (True, ""))
    monkeypatch.setattr(
        gamesandbox, "locate", lambda **_: gamesandbox.Located(binary="/usr/bin/bwrap")
    )


@pytest.fixture
def no_bwrap(monkeypatch):
    monkeypatch.setattr(gamesandbox, "locate", lambda **_: gamesandbox.Located(binary=None))


def _flags(argv: list[str]) -> list[str]:
    return argv[: argv.index("--")]


# ---- the wrapper ---------------------------------------------------------------------------
def test_wrap_can_cut_the_network(tmp_path):
    argv, _ = gamesandbox.wrap(["wine", "x.exe"], {}, prefix=tmp_path / "p", home=tmp_path / "h")
    assert "--unshare-net" not in _flags(argv)  # a game keeps its network
    argv, _ = gamesandbox.wrap(
        ["wine", "x.exe"], {}, prefix=tmp_path / "p", home=tmp_path / "h", network=False
    )
    assert "--unshare-net" in _flags(argv)


def test_the_flatpak_wrap_can_cut_the_network(tmp_path, monkeypatch):
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    common = dict(prefix=tmp_path / "p", home=tmp_path / "h", env_dir=tmp_path)
    argv, _ = gamesandbox.wrap_flatpak(["wine", "x.exe"], {}, **common)
    assert not any("--no-network" in part for part in argv)
    argv, _ = gamesandbox.wrap_flatpak(["wine", "x.exe"], {}, network=False, **common)
    assert any("--no-network" in part for part in argv)


# ---- the Azur backend ----------------------------------------------------------------------
def _backend(tmp_path, events, **profile):
    ctx = make_context(
        tmp_path,
        azurpromilia.KIND,
        {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game"), **profile},
    )
    ctx.emit = events.append
    (tmp_path / "prefix").mkdir(exist_ok=True)
    (tmp_path / "game").mkdir(exist_ok=True)
    return azurpromilia.AzurPromiliaBackend(ctx)


@pytest.fixture
def streamed(monkeypatch):
    seen: list[list[str]] = []

    def fake_stream(cmd, env, on_line=None, cancel=None, cwd=None, **kw):
        seen.append(list(cmd))
        return 0

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)
    return seen


def _quiet_prefix(backend, monkeypatch) -> list[bool]:
    """Returns the ``sandboxed`` flag of each prefix command built (#2059 review)."""
    flags: list[bool] = []

    def command(args, extra_env=None, *, sandboxed=False):
        flags.append(sandboxed)
        return ["umu-run", *args], {"WINEPREFIX": "p"}

    monkeypatch.setattr(backend, "_prefix_command", command)
    monkeypatch.setattr(backend, "_runtime_before_sandbox", lambda argv, env: None)
    return flags


def _reports(events) -> list[tuple[bool, str]]:
    return [(e.data["sandbox"], e.message) for e in events if "sandbox" in (e.data or {})]


def test_the_patcher_runs_sandboxed_offline_with_its_exe_readable(
    tmp_path, monkeypatch, has_bwrap, streamed
):
    events: list = []
    backend = _backend(tmp_path, events)  # Azur's own Sandbox switch: off by default
    flags = _quiet_prefix(backend, monkeypatch)
    exe = write_exe(tmp_path / "cache" / "AP-English-Patcher.exe", "MZ")
    assert (
        backend.run_in_prefix(
            [str(exe), "--cli", "status"], tmp_path, sandbox=True, read_only=(exe,)
        )
        == 0
    )
    (argv,) = streamed
    assert Path(argv[0]).name == "bwrap"
    assert "--unshare-net" in _flags(argv)
    ro = [argv[i + 1] for i, flag in enumerate(argv) if flag == "--ro-bind"]
    assert str(exe.resolve()) in ro
    assert argv[argv.index("--") + 1 :] == ["umu-run", str(exe), "--cli", "status"]
    assert flags == [True]  # the prefix command is built for the Sandbox
    assert [ok for ok, _ in _reports(events)] == [True]
    assert "patcher" in _reports(events)[0][1]


def test_without_bubblewrap_the_patcher_still_runs_and_says_so(
    tmp_path, monkeypatch, no_bwrap, streamed
):
    events: list = []
    backend = _backend(tmp_path, events)
    _quiet_prefix(backend, monkeypatch)
    assert backend.run_in_prefix(["x.exe"], tmp_path, sandbox=True) == 0
    assert streamed == [["umu-run", "x.exe"]]
    reports = _reports(events)
    assert reports and reports[0][0] is False and "patcher runs without it" in reports[0][1]
    # Azur's own Sandbox switch is off: the note must not say Sandbox is on or to turn it off.
    assert "on by default" not in reports[0][1] and "turn Sandbox off" not in reports[0][1]


def test_cpdd_keeps_running_as_before(tmp_path, monkeypatch, has_bwrap, streamed):
    """CPDD has a window and fetches its own data: not sandboxed here (unchanged)."""
    backend = _backend(tmp_path, [])
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: (["umu-run", *args], {"WINEPREFIX": "p"})
    )
    backend.run_in_prefix(["cpdd.exe"], tmp_path)
    assert streamed == [["umu-run", "cpdd.exe"]]
