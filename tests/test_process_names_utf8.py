# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Linux cuts a process name after 15 bytes, which can split a letter of a non-English name.

Reading such a name as strict UTF-8 raised an error that Stop and the full uninstall did not
expect.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nadare.backends import native
from nadare.core import launch_window, uninstall_all

#: One byte, then letters of three bytes each: 15 bytes end inside the fifth letter.
NAME = "a桜の花が咲く庭.exe"


@pytest.fixture
def game(tmp_path: Path):
    program = tmp_path / NAME
    # bash runs under any name; a multicall coreutils "sleep" quits when it is renamed.
    shutil.copy2(shutil.which("bash"), program)
    child = subprocess.Popen(
        [str(program), "--norc", "-c", "read -r _"], stdin=subprocess.PIPE
    )
    comm = Path(f"/proc/{child.pid}/comm")
    for _ in range(200):
        if comm.read_bytes().startswith(b"a\xe6"):
            break
        time.sleep(0.01)
    with pytest.raises(UnicodeDecodeError):
        comm.read_bytes().decode("utf-8")
    yield child
    child.kill()
    child.wait()
    child.stdin.close()


def test_stop_finds_the_windows_of_a_game_with_a_cut_name(game) -> None:
    evidence = launch_window.WindowEvidence(set())
    assert evidence.owned_by_client([game.pid], {7: game.pid, 8: 1}) == {7: game.pid}
    assert evidence.owned_windows([game.pid], {7: game.pid, 8: 1}) == {7: game.pid}


def test_a_window_of_a_child_with_a_cut_name_belongs_to_the_game(game) -> None:
    evidence = launch_window.WindowEvidence(set())
    assert evidence.owned_by_client([os.getpid()], {7: game.pid}) == {7: game.pid}


def test_uninstall_names_a_running_program_with_a_cut_name(game, tmp_path: Path) -> None:
    (found,) = uninstall_all._running_from(tmp_path)
    assert found.startswith("a桜の花が") and found.endswith(f"({game.pid})")


def test_every_program_output_read_as_text_says_what_a_broken_letter_becomes() -> None:
    """``text=True`` alone raises on one bad byte, and most callers only expect OSError."""
    source = Path(launch_window.__file__).parents[1]
    strict = []
    for path in sorted(source.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            words = {word.arg: word.value for word in node.keywords}
            text = words.get("text") or words.get("universal_newlines")
            if isinstance(text, ast.Constant) and text.value is True and "errors" not in words:
                strict.append(f"{path.relative_to(source)}:{node.lineno}")
    # process.popen sets it with setdefault, so a caller can still choose.
    assert [place for place in strict if not place.startswith("core/process.py:")] == []


def test_a_host_scan_with_a_broken_letter_still_finds_osu(tmp_path: Path, monkeypatch) -> None:
    """The scan cuts a long command line at 4096 bytes, maybe inside a letter."""
    path = str(tmp_path / "osu.AppImage")
    answer = f"41\t{path}\t\n42\t{path}\t".encode() + "桜".encode()[:2] + b"\n"

    def run(_argv, **kwargs):
        script = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))"
        return subprocess.run([sys.executable, "-c", script, answer.hex()], **kwargs)

    monkeypatch.setattr(native, "_host_run", run)
    backend = native.OsuBackend.__new__(native.OsuBackend)
    monkeypatch.setattr(native.OsuBackend, "appimage", lambda self: Path(path))
    assert sorted(backend._host_pids()) == [41, 42]
