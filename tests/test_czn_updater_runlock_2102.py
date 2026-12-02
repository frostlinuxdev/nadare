# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Flatpak CZN: the pre-launch updater must not take its own launch's run lock for a game (#2102).

Inside the Flatpak, Launch holds the run lock for the prefix while it runs the updater as a
child process. The updater asked ``runlock.running(prefix)`` whether another window ran the
game; its own parent's lock answered yes, so every launch with an update pending failed with
"the game is already running", and an update with nothing to fetch kept files the game no
longer ships.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from _backend_helpers import make_context
from test_czn_directdl_1557 import V56, _latest, _old_install, czn  # noqa: F401 - fixture
from test_czn_play_webview2 import play  # noqa: F401 - fixture

from nadare.backends.czn import update as czn_update
from nadare.backends.czn.backend import CznBackend
from nadare.core import runlock

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _elsewhere_in_child(prefix: Path, extra_env: dict[str, str]) -> bool:
    """``launching.running_elsewhere(prefix)`` as a child process of this one sees it."""
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {SRC!r})
        from nadare.backends.czn.backend_parts import launching
        print(launching.running_elsewhere({str(prefix)!r}))
        """
    )
    env = {k: v for k, v in os.environ.items() if k != runlock.HELD_ENV}
    env.update({"NADARE_FLATPAK": "1", **extra_env})
    out = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip() == "True"


def test_the_launchs_own_lock_is_not_another_window(tmp_path):
    prefix = tmp_path / "prefix"
    with runlock.hold(prefix):
        assert _elsewhere_in_child(prefix, runlock.held_env(prefix)) is False


def test_without_the_note_the_lock_is_another_window(tmp_path):
    """A process that was not started by the lock's holder still sees the game as running."""
    prefix = tmp_path / "prefix"
    with runlock.hold(prefix):
        assert _elsewhere_in_child(prefix, {}) is True


def test_the_note_covers_only_the_prefix_it_names(tmp_path):
    other, prefix = tmp_path / "other", tmp_path / "prefix"
    with runlock.hold(prefix):
        assert _elsewhere_in_child(prefix, runlock.held_env(other)) is True


def test_launch_hands_its_lock_to_the_updater(play, monkeypatch):  # noqa: F811
    backend, _seen = play
    passed: list[dict[str, str] | None] = []
    monkeypatch.setattr(
        backend,
        "_run_module",
        lambda module, args, **kw: passed.append(kw.get("extra_env")) or 0,
    )
    monkeypatch.setattr(backend, "_webview2_installed", lambda: True)
    monkeypatch.setattr(backend, "secure_mode_enabled", lambda: False)
    backend._launch()
    assert passed and passed[0] == runlock.held_env(backend.prefix())


def test_a_pending_update_applies_under_the_launchs_lock(czn, monkeypatch, tmp_path):  # noqa: F811
    prefix, game, _server = czn
    _old_install(prefix, game, V56, 56)
    _latest(monkeypatch, 57)
    monkeypatch.setenv("NADARE_FLATPAK", "1")
    with runlock.hold(prefix):
        for name, value in runlock.held_env(prefix).items():
            monkeypatch.setenv(name, value)
        assert czn_update.main(["update", "--apply"]) == 0
    assert czn_update.local_version() == 57


def test_the_backend_in_another_window_still_waits(czn, monkeypatch, tmp_path):  # noqa: F811
    """The note is for the updater only: the parent's own backend never carries it."""
    prefix, _game, _server = czn
    monkeypatch.setenv("NADARE_FLATPAK", "1")
    monkeypatch.delenv(runlock.HELD_ENV, raising=False)
    backend = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(prefix)}))
    with runlock.hold(prefix):
        assert backend._running_elsewhere() is True
        assert czn_update.game_running() is True
