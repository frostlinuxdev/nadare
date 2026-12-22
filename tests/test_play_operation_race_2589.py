# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Play and an operation from two processes never use the same game files together (#2589).

Each side takes its own lock first and only then looks at the other's, so whichever comes
second sees the first.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from _backend_helpers import make_context

from nadare.backends import wine
from nadare.backends.czn import CznBackend
from nadare.backends.direct import NteDirectBackend
from nadare.backends.launcher_parts.nikke_backend import NikkeBackend
from nadare.core import operation_policy, process, runlock, sandbox
from nadare.core.backends import BackendError

KINDS = {
    "wine": wine.WineBackend,
    "direct-nte": NteDirectBackend,
    "stove-czn": CznBackend,
    "nikke": NikkeBackend,
}


def _backend(tmp_path, kind):
    profile = {"install_dir": str(tmp_path / "game"), "prefix": str(tmp_path / "prefix")}
    return KINDS[kind](make_context(tmp_path, kind, profile))


def _prefix(backend):
    return getattr(backend, "prefix", None) or backend._prefix


@pytest.mark.parametrize("flatpak", [True, False])
@pytest.mark.parametrize("kind", KINDS)
def test_play_looks_again_once_it_holds_the_run_lock(tmp_path, monkeypatch, kind, flatpak):
    backend = _backend(tmp_path, kind)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: flatpak)
    seen = []

    def blocked(name):
        seen.append((name, runlock.running(_prefix(backend)())))
        return True

    monkeypatch.setattr(process, "launch_blocked", blocked)
    with pytest.raises(BackendError, match="in progress"), backend._run_lock():
        pytest.fail("the game started during an operation")
    assert seen == [(backend.ctx.name, flatpak)]
    assert not runlock.running(_prefix(backend)())


@pytest.mark.parametrize("operation", ["install", "update", "repair", "remake_prefix",
                                       "remake-prefix", "remove_qualities", "apply_patch"])
def test_an_operation_is_refused_while_another_window_plays(tmp_path, monkeypatch, operation):
    backend = _backend(tmp_path, "wine")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    with runlock.hold(backend._prefix()), pytest.raises(BackendError, match="is running") as err:
        operation_policy.refuse_while_played(operation, backend)
    assert err.value.code == 8
    operation_policy.refuse_while_played(operation, backend)


@pytest.mark.parametrize("operation", ["status", "predownload", "stop", "launch", "verify"])
def test_other_commands_still_work_while_another_window_plays(tmp_path, monkeypatch, operation):
    backend = _backend(tmp_path, "wine")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    with runlock.hold(backend._prefix()):
        operation_policy.refuse_while_played(operation, backend)


def test_a_child_of_the_launch_may_update_its_own_game(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "stove-czn")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    with runlock.hold(backend.prefix()):
        for key, value in runlock.held_env(backend.prefix()).items():
            monkeypatch.setenv(key, value)
        operation_policy.refuse_while_played("update", backend)


def test_a_real_operation_in_another_process_stops_play(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "wine")
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    code = (
        "import sys\nfrom nadare.core import operation_policy as p\n"
        "with p.operation_lock('update', sys.argv[1]):\n"
        "    print('held', flush=True); sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, backend.ctx.name],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        with pytest.raises(BackendError, match="in progress"), backend._run_lock():
            pytest.fail("the game started during an update")
    finally:
        child.communicate(timeout=20)
    with backend._run_lock():
        pass


def test_cli_and_window_both_ask(tmp_path):
    from pathlib import Path

    import nadare

    root = Path(nadare.__file__).parent
    for name in ("app.py", "gui/workers.py"):
        assert "operation_policy.refuse_while_played(" in (root / name).read_text(), name
