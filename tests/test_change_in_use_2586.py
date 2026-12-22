# SPDX-License-Identifier: GPL-3.0-or-later
"""Remove and Move see a game started by another Flatpak window (#2586).

Its processes are invisible here; only the run lock it holds says that it runs. The page's
status leaves that lock out on purpose for some games (#1609, #1615), so changing a game's
files asks its own question instead of reusing the page's.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context, write_exe

from nadare.core import backends, inuse, pairedmove, relocate, removal, sandbox
from nadare.core.backends import Status

SRC = str(Path(__file__).resolve().parents[1] / "src")
HOLDER = """
import sys
sys.path.insert(0, sys.argv[1])
from nadare.core import runlock
with runlock.hold(sys.argv[2]):
    print("held", flush=True)
    sys.stdin.read()
"""
KINDS = [
    "wine",
    "direct-nte",
    "direct-tof",
    "direct-strinova",
    "direct-silverpalace",
    "direct-wuwa",
    "launcher-nikke",
]


@pytest.fixture
def held():
    """Hold a prefix's run lock from another process until the test ends."""
    procs = []

    def start(prefix):
        proc = subprocess.Popen(
            [sys.executable, "-c", HOLDER, SRC, str(prefix)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        procs.append(proc)
        assert proc.stdout.readline().strip() == "held"
        return proc

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.stdin.close()
            proc.wait(timeout=10)


def _game(tmp_path, kind, monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    exe = write_exe(tmp_path / "game" / "g.exe")
    ctx = make_context(tmp_path, kind, {"exe_name": str(exe), "install_dir": str(exe.parent)})
    backend = backends.create(ctx.name, ctx.config)
    prefix = backend.prefix() if hasattr(backend, "prefix") else backend._prefix()
    (prefix / "drive_c").mkdir(parents=True)
    save = prefix / "drive_c" / "save.dat"
    save.write_bytes(b"save")
    return ctx, prefix, save


@pytest.mark.parametrize("kind", KINDS)
def test_remove_keeps_a_prefix_in_use_by_another_window(tmp_path, monkeypatch, held, kind):
    ctx, prefix, save = _game(tmp_path, kind, monkeypatch)
    held(prefix)
    keys = [tree.key for tree in removal.removable_trees(ctx.config, ctx.name)]
    result = removal.remove_game(ctx.config, ctx.name, delete_trees=keys)
    assert result.refused and result.profile_kept
    assert save.read_bytes() == b"save"
    assert ctx.name in ctx.config.profiles


@pytest.mark.parametrize("kind", KINDS)
def test_move_refuses_a_prefix_in_use_by_another_window(tmp_path, monkeypatch, held, kind):
    ctx, prefix, _save = _game(tmp_path, kind, monkeypatch)
    pairedmove._check_not_running(ctx.config, ctx.name)
    held(prefix)
    with pytest.raises(relocate.RelocateError, match="running"):
        pairedmove._check_not_running(ctx.config, ctx.name)


@pytest.mark.parametrize("kind", KINDS)
def test_the_settings_page_question_sees_the_other_window(tmp_path, monkeypatch, held, kind):
    ctx, prefix, _save = _game(tmp_path, kind, monkeypatch)
    assert not inuse.status(backends.create(ctx.name, ctx.config)).running
    proc = held(prefix)
    assert inuse.status(backends.create(ctx.name, ctx.config)).running
    proc.stdin.close()
    proc.wait(timeout=10)
    assert not inuse.status(backends.create(ctx.name, ctx.config)).running


def test_an_open_publisher_launcher_counts():
    backend = SimpleNamespace(
        status=lambda: Status(state="installed"), _launcher_running=lambda: True
    )
    assert inuse.holder(backend) == "launcher"
    assert inuse.status(backend).running


def test_a_check_that_cannot_answer_raises():
    def broken():
        raise OSError("no /proc")

    backend = SimpleNamespace(
        status=lambda: Status(state="installed"), _launcher_running=broken
    )
    with pytest.raises(OSError):
        inuse.holder(backend)


def test_no_change_asks_the_page_status_alone():
    """Every path that changes a game's files goes through the shared question."""
    root = Path(SRC) / "nadare"
    for name in (
        "gui/settings_parts/move.py",
        "gui/settings_parts/prefix_tools.py",
        "gui/main_window_parts/found_copies.py",
        "core/pairedmove.py",
        "core/removal.py",
    ):
        text = (root / name).read_text()
        assert "inuse." in text, name
        assert ").status()" not in text and "backend.status()" not in text, name
