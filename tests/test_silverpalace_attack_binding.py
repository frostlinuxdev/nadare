# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hostile and unlucky state around the launcher's binding file (#1979).

``_direct_argv`` calls ``write_binding`` and ``read_game_version`` on every Play, before
the launcher is even looked at. Anything there that blocks or refuses takes Play down
with it, so a file the prefix happens to hold must never be able to hang or brick it.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time

import pytest

from nadare.core import silverpalace_launcher as spl
from nadare.core.sources import silverpalace as sp


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


def _line_for(prefix, game):
    entry = [{"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1}]
    return json.dumps(entry, separators=(",", ":"), ensure_ascii=False)


def _binding_text(line: str, digest: str | None = None) -> str:
    digest = hashlib.sha256(line.encode("utf-8")).hexdigest() if digest is None else digest
    return line + "\n" + digest


def _call(fn, seconds=2.0, allowed=()):
    """Run ``fn`` in a thread; True when it returned (did not block) within ``seconds``.

    An exception other than ``allowed`` is raised here: a crash is not a return.
    """
    errors: list[BaseException] = []

    def run():
        try:
            fn()
        except allowed:
            pass
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if errors:
        raise errors[0]
    return thread, not thread.is_alive()


def _free_fifo(path, thread) -> None:
    """Let a reader blocked on ``path`` finish: open the write end and close it (EOF)."""
    for _ in range(60):
        if not thread.is_alive():
            return
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            time.sleep(0.05)
            continue
        os.close(fd)


# ------------------------------------------------------------------- blocking reads
def test_a_fifo_at_the_binding_path_does_not_block_play(prefix, tmp_path):
    # The binding lives inside the prefix, where other programs write. os.open of a FIFO
    # waits for a writer forever; Play then hangs with no window and no error.
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    thread, returned = _call(
        lambda: spl.write_binding(prefix, tmp_path / "g"), allowed=spl.SilverPalaceLauncherError
    )
    if not returned:
        _free_fifo(path, thread)
        thread.join(10.0)
    assert returned, "write_binding blocked on a FIFO at the binding path"


def test_a_fifo_where_the_version_file_goes_does_not_block_play(tmp_path):
    # read_game_conf is called on every Play too (the version to record), and a FIFO
    # there blocks its open for the same reason.
    game = tmp_path / "game"
    conf = game.joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    os.mkfifo(conf)
    thread, returned = _call(lambda: sp.read_game_conf(game))
    if not returned:
        _free_fifo(conf, thread)
        thread.join(10.0)
    assert returned, "read_game_conf blocked on a FIFO at the version file"


# ------------------------------------------------------------------- the digest line
def test_a_binding_with_a_bad_checksum_is_rewritten(prefix, tmp_path):
    # _read_binding never looks at the second line, so a binding left with a wrong
    # checksum (a crash while the launcher wrote it) counts as "already right" and is
    # never repaired; the launcher then rejects its own binding on every start.
    game = tmp_path / "g"
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(_binding_text(_line_for(prefix, game), "0" * 64), encoding="utf-8")
    assert spl.write_binding(prefix, game) is True
    line, digest = path.read_text(encoding="utf-8").split("\n")
    assert digest == hashlib.sha256(line.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ held cases
def test_a_binding_that_is_a_link_is_replaced_not_followed(prefix, tmp_path):  # held
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me", encoding="utf-8")
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.symlink_to(outside)
    assert spl.write_binding(prefix, tmp_path / "g") is True
    assert not path.is_symlink()
    assert outside.read_text(encoding="utf-8") == "keep me"


def test_a_huge_binding_is_replaced(prefix, tmp_path):  # held
    # The real file is a few hundred bytes. A megabyte without a newline must not crash
    # or be mistaken for a matching binding.
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * (1024 * 1024))
    assert spl.write_binding(prefix, tmp_path / "g") is True
    assert path.stat().st_size < 4096


def test_a_binding_that_is_not_utf8_is_replaced(prefix, tmp_path):  # held
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00bad")
    assert spl.write_binding(prefix, tmp_path / "g") is True
    assert json.loads(path.read_text(encoding="utf-8").split("\n")[0])


def test_two_old_entries_are_reduced_to_the_held_folder(prefix, tmp_path):  # held
    game = tmp_path / "g"
    line = json.dumps(
        [
            {"SilverPalacerPath": "D:\\old", "version": 1},
            {"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1},
        ],
        separators=(",", ":"),
    )
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(_binding_text(line), encoding="utf-8")
    assert spl.write_binding(prefix, game) is True
    assert json.loads(path.read_text(encoding="utf-8").split("\n")[0]) == [
        {"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1}
    ]


def test_a_name_with_quotes_and_a_newline_stays_one_line(prefix, tmp_path):  # held
    game = tmp_path / "Spiele" / 'Spiel "zwei"\nü'
    game.mkdir(parents=True)
    assert spl.write_binding(prefix, game) is True
    text = spl.binding_path(prefix).read_text(encoding="utf-8")
    line, digest = text.split("\n")  # exactly one newline: the name's is escaped
    assert digest == hashlib.sha256(line.encode("utf-8")).hexdigest()
    assert json.loads(line)[0]["SilverPalacerPath"] == sp.windows_path(prefix, game)
    # The launcher wrote it with forward slashes; both spellings are the same folder.
    assert spl.write_binding(prefix, game) is False
