# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Files a game can replace: a link never shows another file, a pipe never blocks (#2729, #2730)."""

import json
import os
import threading

import pytest
from test_nikke_game_auth_cache_1420 import play as play
from test_nikke_launcherless_launch import make_install

from nadare.backends import nte_updates
from nadare.backends.czn import update as czn_update
from nadare.backends.czn.backend import CznBackend as CznBackend
from nadare.backends.nikke import hosts
from nadare.core import atomicfile, directdl, silverpalace_direct
from nadare.core.backends import BackendError


def _ends(call):
    """``call``'s result (or its exception); fails when it waits on the pipe."""
    out = []

    def run():
        try:
            out.append(call())
        except Exception as exc:  # noqa: BLE001 - handed to the test
            out.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), "the read waits on a named pipe"
    return out[0]


def _pipe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    return path


def _session_dir(backend, argv):
    relative = argv[1].split(":\\", 1)[1].replace("\\", "/")
    return (backend.prefix() / "drive_c" / relative).parent


@pytest.mark.parametrize("swap", ["file", "folder"])
def test_nikkes_log_never_shows_another_file(tmp_path, play, swap):
    backend = make_install(tmp_path)
    private = tmp_path / "private"
    private.mkdir()
    (private / "sail_host.log").write_text("a private line\n")
    notes = []

    def game(argv, env, **kwargs):
        work = _session_dir(backend, argv)
        if swap == "file":
            (work / "sail_host.log").symlink_to(private / "sail_host.log")
        else:
            work.rename(work.with_name("moved"))
            work.symlink_to(private, target_is_directory=True)
        return 0

    try:
        play(backend, game, notes)
    except BackendError:
        pass  # the swapped folder has no session either
    assert not [line for line in notes if "a private line" in line]
    assert (private / "sail_host.log").read_text() == "a private line\n"


def test_nikkes_log_is_still_shown(tmp_path, play):
    backend = make_install(tmp_path)
    notes = []

    def game(argv, env, **kwargs):
        (_session_dir(backend, argv) / "sail_host.log").write_text("first\nlast\n")
        return 0

    try:
        play(backend, game, notes)
    except BackendError:
        pass
    assert [line for line in notes if line.startswith("sail: ")] == ["sail: first", "sail: last"]


def test_a_session_pipe_does_not_block_play(tmp_path):
    result = _ends(lambda: hosts.read_auth(_pipe(tmp_path / "session.enc.json")))
    assert isinstance(result, hosts.HostError)


def test_chaos_zero_nightmares_files_do_not_block(tmp_path, monkeypatch):
    upf = _pipe(tmp_path / "GameManifest.upf")
    monkeypatch.setattr(czn_update, "UPF", upf)
    assert _ends(czn_update.local_version) == 0
    backend = CznBackend.__new__(CznBackend)
    monkeypatch.setattr(CznBackend, "upf", lambda self: upf)
    assert _ends(backend._installed_number) is None
    assert _ends(lambda: CznBackend._stub_result(upf)) is None


def test_ntes_launcher_record_does_not_block(tmp_path):
    _pipe(tmp_path / nte_updates.PATCHER_CONFIG)
    assert _ends(lambda: nte_updates.launcher_version(tmp_path)) is None


def test_a_download_record_does_not_block(tmp_path):
    archive = directdl.Archive("g", directdl.RemoteFile("g.zip", "https://x.invalid/g.zip", 1))
    plan = directdl.Plan("T", "1", archives=(archive,))
    _pipe(tmp_path / directdl.STATE_DIR / "g.done")
    assert _ends(lambda: directdl._archive_done(plan, archive, tmp_path)) is False


def test_silver_palaces_registry_does_not_block(tmp_path):
    _pipe(tmp_path / "prefix" / "system.reg")
    data = tmp_path / "data"
    data.mkdir()
    assert len(_ends(lambda: silverpalace_direct.device_id(data, tmp_path / "prefix"))) == 36


def test_reading_inside_a_folder(tmp_path):
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f").write_text(json.dumps("ok"))
    (root / "link").symlink_to(root / "a", target_is_directory=True)
    linked_root = tmp_path / "games"
    linked_root.symlink_to(root, target_is_directory=True)
    read = atomicfile.read_regular_inside
    assert read(root, "a/f", max_bytes=99) == b'"ok"'
    assert read(linked_root, "a/f", max_bytes=99) == b'"ok"'  # the user's own link
    for bad in ("link/f", "../root/a/f", "/etc/passwd", "a", "", "a/missing"):
        with pytest.raises(OSError):
            read(root, bad, max_bytes=99)
