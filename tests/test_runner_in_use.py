# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A runner that a game is using right now is never deleted.

After a runner update no game's settings name the old build any more, but a game started
before the update still runs on it. In the Flatpak that game's processes are invisible to
another window, so a lock says it.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from nadare.core import paths, process, runners


@pytest.fixture
def runner():
    folder = paths.runners_dir() / "GE-Proton10-1"
    folder.mkdir(parents=True)
    (folder / "proton").write_text("#!/bin/sh\n")
    return folder


def _wait(check, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_a_runner_with_a_visible_process_is_kept(runner):
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", str(runner / "proton")],
        stdin=subprocess.PIPE,
    )
    try:
        assert runners.remove(runner) is False
        assert (runner / "proton").is_file()
    finally:
        child.communicate(b"")
    assert runners.remove(runner) is True


@pytest.mark.parametrize("named_by", ["env", "argument"])
def test_a_runner_in_use_in_another_window_is_kept(runner, tmp_path, monkeypatch, named_by):
    # Another Flatpak window: its processes cannot be seen from here.
    monkeypatch.setattr(process.ProcessScanRound, "records", lambda self: ())
    started, stop = tmp_path / "started", tmp_path / "stop"
    code = (
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
    )
    args = [sys.executable, "-c", code, str(started), str(stop)]
    env = process.build_env(None)
    if named_by == "env":
        env["PROTONPATH"] = str(runner)
    else:
        args.append(str(runner / "proton"))
    game = threading.Thread(target=process.run, args=(args,), kwargs={"env": env})
    game.start()
    try:
        assert _wait(started.exists)
        assert runners.remove(runner) is False
        assert (runner / "proton").is_file()
    finally:
        stop.touch()
        game.join(timeout=20)
    assert runners.remove(runner) is True


def test_two_games_can_use_one_runner_and_another_runner_can_go(runner, monkeypatch):
    from nadare.core import runneruse

    monkeypatch.setattr(process.ProcessScanRound, "records", lambda self: ())
    other = paths.runners_dir() / "GE-Proton10-2"
    other.mkdir()
    env = {"PROTONPATH": str(runner)}
    with runneruse.hold([], env):
        with runneruse.hold([], env):
            assert runners.remove(other) is True
        assert runners.remove(runner) is False
    assert runners.remove(runner) is True


def test_a_runner_used_through_a_link_is_kept(runner, monkeypatch):
    from nadare.core import runneruse

    monkeypatch.setattr(process.ProcessScanRound, "records", lambda self: ())
    link = paths.runners_dir() / "current"
    link.symlink_to(runner)
    with runneruse.hold([], {"PROTONPATH": str(link)}):
        assert runners.remove(runner) is False
        assert runners.remove(link) is False


def test_a_runner_from_elsewhere_makes_no_lock(tmp_path):
    from nadare.core import runneruse

    with runneruse.hold(["/bin/true"], {"PROTONPATH": str(tmp_path / "Proton 9.0")}):
        pass
    assert not (paths.state_dir() / runneruse.FOLDER).exists()


def test_the_window_says_why_a_runner_was_kept(runner, qapp, monkeypatch):
    from nadare.core import runneruse
    from nadare.gui import runners_dialog

    told: list[str] = []
    monkeypatch.setattr(
        runners_dialog.QMessageBox, "warning", lambda *args: told.append(args[-1])
    )
    dialog = runners_dialog.ManageRunnersDialog({})
    try:
        with runneruse.hold([], {"PROTONPATH": str(runner)}):
            dialog.start_delete(runner)
            assert _wait(lambda: qapp.processEvents() or bool(told))
        assert told == [
            "Could not delete GE-Proton10-1. A game or a tool is using it. Close it first."
        ]
        assert runner.is_dir()
    finally:
        dialog.deleteLater()


def test_the_czn_launch_holds_its_runner(runner, monkeypatch):
    from types import SimpleNamespace

    from nadare.backends.czn.backend_parts import streaming

    owner = next(
        value for value in vars(streaming).values()
        if isinstance(value, type) and "_stream_child" in vars(value)
    )
    seen: list[bool] = []

    def child(cmd, env, **options):
        seen.append(runners.remove(runner))
        return 0

    fake = SimpleNamespace(_stream_child=child)
    assert owner._stream(fake, ["umu-run"], {"PROTONPATH": str(runner)}) == 0
    assert seen == [False]
