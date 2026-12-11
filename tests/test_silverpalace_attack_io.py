# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hostile inputs for the Silver Palace launcher's two small data files (#1979).

Nadare reads ``SDKGamedata/Version/game.conf.dat`` (the launcher's version file) and
``AppData/Roaming/SilverPalaceLauncherGlobal/game_install_binding.conf.dat`` (the folder
the launcher starts from). Both sit in folders the game and the player can write, so they
are attacker-controlled: a FIFO, a link, a folder, a huge or corrupt file must never hang or
trap Nadare, and Play must never write through a link.

A test that fails here documents a bug in the current code, not a mistake in the test.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import threading
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import backends
from nadare.core import silverpalace_launcher as spl
from nadare.core.backends import BackendError
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)


@pytest.fixture
def prefix(tmp_path):
    root = tmp_path / "prefix"
    (root / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return root


@pytest.fixture
def backend(tmp_path, prefix, monkeypatch):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    # No launcher runs on the test host, but a scan of /proc is not this test's subject.
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    return b


def _fake_launcher(monkeypatch, prefix):
    """Play must not download the publisher's installer in a test."""
    exe = spl.launcher_path(prefix)

    def ensure(pfx, **_kw):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    return exe


def _run_within(seconds: float, what: str, call):
    """The call's result, or a failure when it has not returned in ``seconds``.

    A hostile file makes the current code block in ``open(2)``; the test must report that
    instead of hanging the run, so the call runs on a thread that is left behind if stuck.
    """
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test below
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        pytest.fail(f"{what} did not return within {seconds}s: it blocks on the file forever")
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    return box.get("value")


def _fields(text: str):
    line, digest = text.split("\n")
    assert hashlib.sha256(line.encode("utf-8")).hexdigest() == digest
    return json.loads(line)


def _write_conf(backend, version: str, *, newline: str = "\n") -> Path:
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    text = sp.game_conf_text(
        version, sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
    )
    line, digest = text.split("\n")
    conf.write_bytes((line + newline + digest + newline).encode("utf-8"))
    return conf


# ---------------------------------------------------------------- a FIFO must never block
def test_a_fifo_at_the_version_file_does_not_block_the_read(backend):
    """status, Check files and Play all read this file; a FIFO stalls them forever.

    The codebase already refuses FIFOs for its own small files (``gameversion._read_small``,
    #2015/#2267: O_NONBLOCK before the regular-file check). ``read_game_conf`` opens first
    and only then asks whether it is a regular file.
    """
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    os.mkfifo(conf)
    assert _run_within(2.0, "reading the version file", lambda: sp.read_game_version(
        backend.install_dir()
    )) is None


def test_a_fifo_at_the_version_file_does_not_block_play(backend, monkeypatch):
    """Play reads the file through ``_adopt_launcher_version`` before it opens the launcher."""
    _fake_launcher(monkeypatch, backend.prefix())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    os.mkfifo(conf)
    argv = _run_within(
        2.0, "building the launcher command", lambda: backend._direct_argv(backend.direct_target())
    )
    assert argv and argv[0].endswith("Launcher.exe")


def test_a_fifo_at_the_binding_does_not_block_play(prefix, tmp_path):
    """The binding is the launcher's own file in a folder the game can write."""
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    written = _run_within(2.0, "writing the launcher binding", lambda: spl.write_binding(
        prefix, tmp_path / "game"
    ))
    assert written is True
    assert _fields(path.read_text(encoding="utf-8"))[0]["SilverPalacerPath"] == sp.windows_path(
        prefix, tmp_path / "game"
    )


# ---------------------------------------------------------------- odd files are left alone
def test_a_huge_version_file_is_ignored_and_left_as_it_is(backend, monkeypatch):
    """64 KiB is far past the real file's few hundred bytes; it is not a version file.

    It is left alone (an unreadable file may be a newer launcher's form, "Play never writes
    over a version file it cannot read"), and a Repair writes a fresh one.
    """
    _fake_launcher(monkeypatch, backend.prefix())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_bytes(b"x" * (64 * 1024 + 1))
    backend._write_version_file("1.0.0.0", "silverpalace")
    assert sp.read_game_conf(backend.install_dir()) is None
    backend._direct_argv(backend.direct_target())
    assert conf.stat().st_size == 64 * 1024 + 1


def test_a_folder_where_the_version_file_belongs_never_breaks_play(backend, monkeypatch):
    """A folder is not a file; Play must not raise on it and must not delete it."""
    _fake_launcher(monkeypatch, backend.prefix())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.mkdir(parents=True)
    backend._write_version_file("1.0.0.0", "silverpalace")
    assert sp.read_game_conf(backend.install_dir()) is None
    backend._direct_argv(backend.direct_target())
    assert conf.is_dir()
    # A sync's own write keeps its promise too: a read-only or odd folder is not a failure.
    backend._write_game_conf("1.0.1.0")
    assert conf.is_dir()


def test_play_does_not_write_through_a_linked_version_file(backend, monkeypatch, tmp_path):
    """The game folder is writable by the game: a link there must not reach another file."""
    _fake_launcher(monkeypatch, backend.prefix())
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"not the launcher's file")
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.symlink_to(outside)
    assert sp.read_game_version(backend.install_dir()) is None
    backend._direct_argv(backend.direct_target())
    assert outside.read_bytes() == b"not the launcher's file"
    assert conf.is_symlink()


def test_a_dangling_version_link_is_not_written_over(backend, monkeypatch, tmp_path):
    # held: a link is never followed, and Play leaves it for the user to fix.
    # UNSURE: leaving a dangling link means the launcher keeps offering a re-download.
    _fake_launcher(monkeypatch, backend.prefix())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.symlink_to(tmp_path / "gone.dat")
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    assert conf.is_symlink()
    assert not (tmp_path / "gone.dat").exists()


def test_a_bom_version_file_is_not_trusted(backend):
    # held: a BOM changes the line the hash covers, so the file was not written as it is.
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    text = sp.game_conf_text(
        "1.0.1.0", sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
    )
    conf.write_bytes(codecs.BOM_UTF8 + text.encode("utf-8"))
    assert sp.read_game_version(backend.install_dir()) is None


def test_a_crlf_version_file_is_read_whatever_its_digest_covers(backend):
    # Windows line endings are a normal file, not a corrupt one. A Windows writer computes
    # the digest over the JSON text it holds; whether that text carries the "\r" decides what
    # the file looks like. Nadare must read both forms.
    conf = _write_conf(backend, "1.0.1.0", newline="\r\n")
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"
    assert conf.read_bytes().endswith(b"\r\n")


def test_a_crlf_version_file_whose_digest_covers_the_cr_is_read(backend):
    # held: this form already works, so only the other CRLF form is the gap.
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    line = sp.game_conf_text(
        "1.0.1.0", sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
    ).split("\n")[0]
    digest = hashlib.sha256(line.encode() + b"\r").hexdigest()
    conf.write_bytes(line.encode() + b"\r\n" + digest.encode() + b"\r\n")
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


def test_an_upper_case_digest_is_the_same_digest(backend):
    # held: hex digits do not carry meaning in their case.
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    text = sp.game_conf_text(
        "1.0.1.0", sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
    )
    line, digest = text.split("\n")
    conf.write_text(line + "\n" + digest.upper(), encoding="utf-8")
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


def test_a_wrong_digest_hides_the_version(backend, monkeypatch):
    # held: a file edited after the launcher wrote it is not a version Nadare trusts.
    _fake_launcher(monkeypatch, backend.prefix())
    conf = _write_conf(backend, "1.0.1.0")
    line, digest = conf.read_text(encoding="utf-8").split("\n")[:2]
    wrong = ("0" if digest[0] != "0" else "1") + digest[1:]
    conf.write_text(line + "\n" + wrong, encoding="utf-8")
    backend._write_version_file("1.0.0.0", "silverpalace")
    assert sp.read_game_version(backend.install_dir()) is None
    backend._direct_argv(backend.direct_target())
    assert sp.read_game_version(backend.install_dir()) is None


# ---------------------------------------------------------------- paths and repeated Play
def test_a_folder_with_spaces_and_unicode_round_trips(prefix, tmp_path):
    # held: the publisher's file is UTF-8 with the path the game sees.
    game = tmp_path / "Games" / "Silver Palace – Ünïcode (测试)"
    game.mkdir(parents=True)
    assert spl.write_binding(prefix, game) is True
    field = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))[0]
    assert field["SilverPalacerPath"] == sp.windows_path(prefix, game)
    assert "Silver Palace – Ünïcode (测试)" in field["SilverPalacerPath"]
    assert sp.windows_path(prefix, game).startswith("Z:\\")


def test_play_twice_writes_the_same_files(backend, monkeypatch, prefix):
    # held: a second Play (a double click) does not disturb the first one's files.
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    before_conf = conf.read_bytes()
    before_binding = spl.binding_path(prefix).read_bytes()
    backend._direct_argv(backend.direct_target())
    assert conf.read_bytes() == before_conf
    assert spl.binding_path(prefix).read_bytes() == before_binding
    assert sp.read_game_version(backend.install_dir()) == "1.0.0.0"


def test_play_with_a_moved_game_folder_writes_nothing_back(backend, tmp_path):
    # held: Play refuses at the missing executable and does not recreate the folder.
    moved = tmp_path / "game-moved"
    backend.install_dir().rename(moved)
    with pytest.raises(BackendError, match="game executable not found"):
        backend.launch()
    assert not backend.install_dir().exists()
    assert not (moved / ".nadare-version.json").exists()


def test_a_corrupt_launch_args_record_is_ignored(backend):
    # held: the record is a game-writable file; a bad field is not a crash.
    backend._write_version_file("1.0.0.0", "silverpalace", {"launch_args": "-X=1"})
    assert backend.launch_extra_args() == []


def test_the_install_date_of_the_first_install_is_kept(backend):
    # held: the launcher shows the install date; a version change is not a new install.
    backend._write_game_conf("1.0.0.0")
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    first = sp.read_game_conf(backend.install_dir())
    assert first is not None and first.get("GameInstallTime")
    later = [
        dict(item)
        for item in _fields(conf.read_text(encoding="utf-8"))
    ]
    for item in later:
        if "GameInstallTime" in item:
            item["GameInstallTime"] = "2001-02-03"
    line = json.dumps(later, separators=(",", ":"), ensure_ascii=False)
    conf.write_text(
        line + "\n" + hashlib.sha256(line.encode("utf-8")).hexdigest(), encoding="utf-8"
    )
    backend._write_game_conf("1.0.1.0")
    assert sp.read_game_conf(backend.install_dir())["GameInstallTime"] == "2001-02-03"
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"
