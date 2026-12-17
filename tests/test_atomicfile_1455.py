# SPDX-License-Identifier: GPL-3.0-or-later
"""#1455 R4-6: one atomic small-file writer.

The copies disagreed: the Wine registry writers (netmarble, winebus) never fsynced, so a crash
could leave an empty ``user.reg``/``system.reg``; the cache writers used a pid-only temp name and
left it behind on failure; only some kept a symlinked config a symlink.
"""

from __future__ import annotations

import ast
import json
import os
import stat
from pathlib import Path

import pytest

from nadare.core import atomicfile

SRC = Path(__file__).resolve().parents[1] / "src" / "nadare"


def test_writes_text_and_bytes(tmp_path):
    atomicfile.write(tmp_path / "a.txt", "héllo\r\n")
    atomicfile.write(tmp_path / "b.bin", b"\x00\xff")
    assert (tmp_path / "a.txt").read_bytes() == "héllo\r\n".encode()  # no newline translation
    assert (tmp_path / "b.bin").read_bytes() == b"\x00\xff"


def test_surrogates_survive(tmp_path):
    text = b"key=\xff\xfe".decode("utf-8", "surrogateescape")  # a registry file read as such
    atomicfile.write(tmp_path / "user.reg", text)
    assert (tmp_path / "user.reg").read_bytes() == b"key=\xff\xfe"


def test_mode_explicit_kept_or_private(tmp_path):
    atomicfile.write(tmp_path / "x", "1", mode=0o644)
    assert (tmp_path / "x").stat().st_mode & 0o777 == 0o644
    atomicfile.write(tmp_path / "x", "2")  # an existing file keeps its mode
    assert (tmp_path / "x").stat().st_mode & 0o777 == 0o644
    atomicfile.write(tmp_path / "new", "3")  # a new file is private
    assert (tmp_path / "new").stat().st_mode & 0o777 == 0o600


def test_data_is_synced_before_the_rename(tmp_path, monkeypatch):
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(atomicfile.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd)))
    monkeypatch.setattr(
        atomicfile.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))
    )
    atomicfile.write(tmp_path / "f", "x")
    assert order.index("fsync") < order.index("replace")


def test_a_symlink_is_replaced_unless_followed(tmp_path):
    real = tmp_path / "real.vdf"
    real.write_text("old")
    link = tmp_path / "link.vdf"
    link.symlink_to(real)
    atomicfile.write(link, "followed", follow_symlink=True)
    assert link.is_symlink() and real.read_text() == "followed"
    atomicfile.write(link, "replaced")
    assert not link.is_symlink() and link.read_text() == "replaced"
    assert real.read_text() == "followed"


def test_a_failed_write_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    folder = tmp_path / "w"  # tmp_path itself holds the test's fake home (conftest)
    folder.mkdir()
    target = folder / "f"
    target.write_text("old")

    def boom(a, b):
        raise OSError("disk full")

    monkeypatch.setattr(atomicfile.os, "replace", boom)
    with pytest.raises(OSError):
        atomicfile.write(target, "new")
    assert target.read_text() == "old"
    assert sorted(p.name for p in folder.iterdir()) == ["f"]


def test_make_parent(tmp_path):
    atomicfile.write(tmp_path / "a" / "b" / "c.json", "{}", make_parent=True)
    assert (tmp_path / "a" / "b" / "c.json").read_text() == "{}"
    with pytest.raises(FileNotFoundError):
        atomicfile.write(tmp_path / "missing" / "c.json", "{}")


# The writers #1455 R4-6 names go through the helper (no private temp+rename left in them).
MIGRATED = [
    "core/netmarble.py",
    "core/winebus.py",
    "core/shortcuts.py",
    "core/logview.py",
    "core/steamtools.py",
    "core/journal.py",
    "core/indexfetch.py",
    "core/updatecheck.py",
    "core/notices.py",
]


@pytest.mark.parametrize("rel", MIGRATED)
def test_migrated_writers_have_no_private_copy(rel):
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    names = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef)
        and n.name in ("_atomic_write", "_atomic_write_bytes", "_write_atomic", "_atomic_json")
    }
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in names | {"_write_cache"}:
            src = ast.unparse(fn)
            own = "mkstemp" in src or ".part" in src
            assert not own, f"{rel}:{fn.name} still rolls its own"
            assert "atomicfile.write" in src, f"{rel}:{fn.name} should call atomicfile.write"


# Private writers that copied the temp+rename by hand; they now go through the helper too.
# ``backends/czn/auth.py`` keeps its own: it runs as a standalone helper without Nadare.
PRIVATE_WRITERS = [
    ("backends/czn/backend_parts/credentials.py", "_write_private"),
    ("core/kurotokens.py", "_write"),
    ("core/steamundo.py", "_write"),
    ("backends/winegame_parts/versions.py", "_write_install_marker"),
    ("core/flatpakmove.py", "_write_json"),
    ("core/secrets.py", "_save_file"),
]


@pytest.mark.parametrize(("rel", "name"), PRIVATE_WRITERS)
def test_private_writers_use_the_helper(rel, name):
    tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
    found = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name]
    assert found, f"{rel}:{name} is gone"
    src = ast.unparse(found[0])
    assert "mkstemp" not in src, f"{rel}:{name} still rolls its own"
    assert "atomicfile.write" in src, f"{rel}:{name} should call atomicfile.write"


def test_kuro_tokens_and_steam_undo_files_stay_private(tmp_path):
    from nadare.core import kurotokens, steamundo

    tokens = tmp_path / "kuro" / "tokens.json"
    kurotokens._write(tokens, b"{}")
    assert tokens.read_bytes() == b"{}"
    assert stat.S_IMODE(tokens.stat().st_mode) == 0o600

    steamundo._write({"a": 1}, tmp_path / "state")
    undo = steamundo._path(tmp_path / "state")
    assert json.loads(undo.read_text()) == {"a": 1}
    assert stat.S_IMODE(undo.stat().st_mode) == 0o600
    assert [p.name for p in undo.parent.iterdir()] == [undo.name]


def test_flatpak_move_journal_keeps_its_format_and_stays_private(tmp_path):
    from nadare.core import flatpakmove

    path = tmp_path / "move" / "journal.json"
    flatpakmove._write_json(path, {"b": 1, "a": [2]})
    assert path.read_text(encoding="utf-8") == '{\n  "a": [\n    2\n  ],\n  "b": 1\n}\n'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["journal.json"]


def test_install_marker_replaces_a_planted_link_and_stays_private(tmp_path):
    from nadare.backends.winegame_parts.versions import INSTALL_MARKER, VersionsMixin

    class Backend(VersionsMixin):
        def install_dir(self):
            return tmp_path / "game"

    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    marker = tmp_path / "game" / INSTALL_MARKER
    marker.parent.mkdir()
    marker.symlink_to(victim)
    Backend()._write_install_marker(("1.0", "2.0"))
    assert victim.read_text() == "keep"
    assert not marker.is_symlink()
    assert marker.read_text() == "sync in progress\nupdate from 1.0 to 2.0\n"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert [p.name for p in marker.parent.iterdir()] == [INSTALL_MARKER]


def test_secret_fallback_file_keeps_its_format_and_is_private_again(tmp_path):
    from nadare.core import secrets

    path = tmp_path / "cfg" / "secrets.json"
    store = secrets.SecretStore(path)
    store._save_file({"b": "2", "a": "1"})
    assert path.read_text(encoding="utf-8") == '{\n  "a": "1",\n  "b": "2"\n}\n'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)  # a backup tool restored it loosely: the next save is private again
    store._save_file({})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["secrets.json"]


def test_game_state_readers_skip_pipes_without_waiting(tmp_path, monkeypatch):
    from nadare.core import hoyovoices, installedfiles, runners

    path = tmp_path / "input"
    os.mkfifo(path)
    original = os.open

    def check_flags(name, flags, *args, **kwargs):
        if name == path:
            assert flags & os.O_NONBLOCK
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", check_flags)
    monkeypatch.setattr(installedfiles, "record_path", lambda _: path)
    assert installedfiles.read(tmp_path, "game") == {}
    assert hoyovoices._current(path) is None
    assert runners._small_text(path) is None
