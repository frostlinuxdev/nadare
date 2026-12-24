# SPDX-License-Identifier: GPL-3.0-or-later
"""#2672: a game that already runs is not started a second time, on any package.

Only the Flatpak's run lock stopped a second Play. A desktop shortcut pressed twice, or a Play
after Nadare was killed, started the game again beside the first one.
"""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from nadare.core import launchgate, runlock
from nadare.core.backends import BackendError
from nadare.core.config import Config
from nadare.core.events import Cancel, Cancelled

_HOLDER = """
import sys, time
from nadare.core import runlock
with runlock.one_play(sys.argv[1]):
    print("held", flush=True)
    time.sleep(60)
"""


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(runlock, "PLAY_WAIT", 0.3)
    monkeypatch.setattr(launchgate, "check", lambda backend, **_kw: None)


class _Backend:
    kind = "script"

    def __init__(self, tmp_path, running=()):
        self.ctx = SimpleNamespace(
            name="game", profile={}, config=Config.load(tmp_path / "config.json"), cancel=Cancel()
        )
        self.answers = list(running)
        self.started = 0

    def game_processes(self):
        return lambda: self.answers.pop(0) if len(self.answers) > 1 else bool(
            self.answers and self.answers[0]
        )

    def launch(self):
        self.started += 1
        return 0


def test_play_is_refused_while_the_game_runs(tmp_path):
    backend = _Backend(tmp_path, [True])
    with pytest.raises(BackendError, match="already running"):
        launchgate.play(backend)
    assert backend.started == 0


def test_play_waits_for_a_game_that_is_closing(tmp_path):
    backend = _Backend(tmp_path, [True, False])
    assert launchgate.play(backend) == 0
    assert backend.started == 1


def test_play_is_refused_while_another_nadare_starts_it(tmp_path):
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, "game"], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        backend = _Backend(tmp_path)
        with pytest.raises(BackendError, match="already running"):
            launchgate.play(backend)
        assert backend.started == 0
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    assert launchgate.play(backend) == 0, "a killed Nadare keeps nothing"


def test_the_wait_can_be_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(runlock, "PLAY_WAIT", 30.0)
    backend = _Backend(tmp_path, [True])
    backend.ctx.cancel.cancel()
    with pytest.raises(Cancelled):
        launchgate.play(backend)


def test_a_folder_that_cannot_be_written_does_not_stop_play(tmp_path, monkeypatch):
    blocked = tmp_path / "file"
    blocked.write_text("")
    monkeypatch.setattr(runlock.paths, "state_dir", lambda: blocked)
    backend = _Backend(tmp_path)
    assert launchgate.play(backend) == 0


def test_a_failing_process_check_does_not_stop_play(tmp_path):
    backend = _Backend(tmp_path)
    backend.game_processes = lambda: (_ for _ in ()).throw(OSError("no /proc"))
    assert launchgate.play(backend) == 0
