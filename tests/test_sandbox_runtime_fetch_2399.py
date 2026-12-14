# SPDX-License-Identifier: GPL-3.0-or-later
"""The Sandbox's Steam Runtime gets the runtime itself (#2399).

Option A (#2395) used only a steamrt4 that an earlier umu launch had left in Nadare's data, so
on a fresh install it always fell back to the plain direct path. Now, when the runtime is
missing, Nadare has its own
umu download it: ``UMU_NO_PROTON=1 RUNTIMEPATH=steamrt4 umu-run /bin/true`` fetches and checks
the runtime and starts nothing but ``true`` in it. This runs outside the game's Sandbox, in
Nadare itself, before the game is started.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import steamrtbox, umu
from nadare.core.events import Cancelled


def _runtime(base: Path) -> Path:
    """What ``runtime_dir`` accepts: the wrap binary and a platform."""
    rt = base / "umu" / "steamrt4"
    wrap = rt / "pressure-vessel" / "bin" / "pressure-vessel-wrap"
    wrap.parent.mkdir(parents=True)
    wrap.write_text("#!/bin/sh\n")
    (rt / "steamrt4_platform_4.0").mkdir(parents=True)
    return rt


@pytest.fixture
def base(tmp_path, monkeypatch):
    b = tmp_path / "umu-runtime"
    monkeypatch.setattr(umu, "runtime_base", lambda: b)
    monkeypatch.setattr(umu, "resolve", lambda *a, **k: tmp_path / "umu-run")
    monkeypatch.setattr(umu, "run_argv", lambda exe, args: [str(exe), *args])
    return b


def test_runtime_fixture_is_accepted(tmp_path):
    rt = _runtime(tmp_path)
    assert steamrtbox.runtime_dir(rt) == rt


def test_a_present_runtime_downloads_nothing(base, monkeypatch):
    rt = _runtime(base)
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: rt)
    assert steamrtbox.fetch_runtime(run=lambda *a, **k: pytest.fail("ran umu")) == rt


def test_a_shared_runtime_is_left_alone(base, monkeypatch, tmp_path):
    shared = _runtime(tmp_path / "shared")
    bwrap = shared / "pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap"
    bwrap.parent.mkdir(parents=True)
    bwrap.write_text("shared")
    monkeypatch.setattr(umu, "shared_runtime_roots", lambda: [shared.parent])

    def run(argv, **k):
        assert not (base / "umu").exists()
        _runtime(base)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert steamrtbox.fetch_runtime(run=run) == base / "umu/steamrt4"
    assert not (base / "umu/steamrt4" / bwrap.relative_to(shared)).exists()
    assert bwrap.read_text() == "shared"
    assert list(shared.parent.iterdir()) == [shared]


def test_umu_downloads_it_with_no_proton_and_no_game(base, monkeypatch, tmp_path):
    seen = {}
    found = []
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: found[0] if found else None)

    def run(argv, *, env, emit=None, cancel=None, **k):
        seen.update(argv=argv, env=env)
        found.append(base / "umu" / "steamrt4")
        return subprocess.CompletedProcess(argv, 0, "", "")

    events = []
    got = steamrtbox.fetch_runtime(emit=events.append, run=run)
    assert got == base / "umu" / "steamrt4"
    assert seen["argv"] == [str(tmp_path / "umu-run"), "/bin/true"]
    env = seen["env"]
    assert env["UMU_NO_PROTON"] == "1" and env["RUNTIMEPATH"] == "steamrt4"
    assert env["UMU_FOLDERS_PATH"] == str(base)
    assert "PROTONPATH" not in env and "WINEPREFIX" not in env
    assert any("Steam Runtime" in getattr(e, "message", "") for e in events)


def test_a_failed_download_gives_none(base, monkeypatch):
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)

    def run(argv, **k):
        return subprocess.CompletedProcess(argv, 1, "", "")

    assert steamrtbox.fetch_runtime(run=run) is None


def test_no_umu_gives_none(base, monkeypatch):
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)
    monkeypatch.setattr(umu, "resolve", lambda *a, **k: None)
    assert steamrtbox.fetch_runtime(run=lambda *a, **k: pytest.fail("ran")) is None


def test_an_error_starting_umu_gives_none(base, monkeypatch):
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)

    def run(argv, **k):
        raise OSError("no exec")

    assert steamrtbox.fetch_runtime(run=run) is None


def test_stop_is_not_swallowed(base, monkeypatch):
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)

    def run(argv, **k):
        raise Cancelled("stop")

    with pytest.raises(Cancelled):
        steamrtbox.fetch_runtime(run=run)


# ---- the launch path ------------------------------------------------------------------------


def _fake(data):
    return SimpleNamespace(
        ctx=SimpleNamespace(config=SimpleNamespace(data=data), emit=None, cancel=None),
        lines=[],
        info=lambda self_message, **_d: None,
    )


def test_the_launch_fetches_a_missing_runtime(monkeypatch, tmp_path):
    from nadare.core.sandboxed import SandboxMixin

    tree = steamrtbox.Tree(tmp_path)
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)
    monkeypatch.setattr(steamrtbox, "fetch_runtime", lambda **k: tmp_path)
    picked = []
    monkeypatch.setattr(
        steamrtbox, "ready", lambda runtime, **k: picked.append(runtime) or (tree, None)
    )
    fake = _fake({steamrtbox.CONFIG_KEY: True})
    argv = ["/r/GE-Proton/proton", "waitforexitandrun", "Game.exe"]
    assert SandboxMixin._steam_runtime_tree(fake, argv, "this game") is tree
    assert picked == [tmp_path]


def test_off_fetches_nothing(monkeypatch):
    from nadare.core.sandboxed import SandboxMixin

    monkeypatch.setattr(steamrtbox, "fetch_runtime", lambda **k: pytest.fail("fetched"))
    fake = _fake({})
    assert SandboxMixin._steam_runtime_tree(fake, ["/r/proton", "run", "x"], "g") is None
