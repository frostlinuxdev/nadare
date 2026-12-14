# SPDX-License-Identifier: GPL-3.0-or-later
"""Reliability fixes from the 2026-12-07 audit (#2322).

Records Nadare reads back to decide what is installed are written durably (unique temp file,
fsync, folder sync), a removal keeps going past one file it cannot delete, and a filesystem
without ``flock`` is not reported as a busy profile.
"""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from nadare.core import atomicfile, directdl, libraries, process, removal, shortcuts


@pytest.fixture
def writes(monkeypatch):
    calls: list[tuple[Path, dict]] = []
    real = atomicfile.write

    def spy(path, data, **kw):
        calls.append((Path(path), kw))
        return real(path, data, **kw)

    monkeypatch.setattr(atomicfile, "write", spy)
    return calls


def test_an_install_receipt_is_written_durably(tmp_path, writes):
    record = tmp_path / "rec" / "a.done"
    directdl._write_record(record, {"sha256": "x"})
    assert json.loads(record.read_text()) == {"sha256": "x"}
    assert writes == [(record, {"mode": 0o644, "make_parent": True, "sync_dir": True})]
    assert sorted(p.name for p in record.parent.iterdir()) == ["a.done"]


def test_an_install_receipt_replaces_a_planted_link_without_following_it(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    record = tmp_path / "a.done"
    record.symlink_to(victim)
    directdl._write_record(record, {"sha256": "x"})
    assert victim.read_text() == "keep"
    assert not record.is_symlink()


def test_the_game_folder_manifest_is_written_durably(tmp_path, writes):
    game = tmp_path / "Game"
    (game / "install").mkdir(parents=True)
    profile = {"backend": "wine", "title": "Game", "install_dir": str(game / "install")}
    target = libraries.write_manifest(profile, game)
    assert target == game / libraries.MANIFEST_NAME
    assert [(p, kw.get("sync_dir")) for p, kw in writes] == [(target, True)]


def test_the_steam_shortcuts_backup_is_written_atomically(tmp_path, monkeypatch):
    # A plain write_bytes could leave a truncated backup that is then never rewritten.
    vdf = tmp_path / "shortcuts.vdf"
    original = shortcuts.vdf_dumps([])
    vdf.write_bytes(original)
    writes = []
    monkeypatch.setattr(shortcuts, "steam_running", lambda: False)
    monkeypatch.setattr(
        shortcuts, "_atomic_write_bytes", lambda path, data, mode: writes.append((path, data))
    )
    shortcuts.add_steam_shortcut(vdf, "one", "Game", ["nadare"], icon="icon")
    assert writes[:2] == [
        (tmp_path / "shortcuts.vdf.nadare-bak", original),
        (tmp_path / "shortcuts.vdf.nadare-prev", original),
    ]
    assert writes[2][0] == vdf


def test_removal_keeps_going_past_a_file_it_cannot_delete(tmp_path, monkeypatch):
    root = tmp_path / "game"
    (root / "a").mkdir(parents=True)
    stuck = root / "a" / "stuck.bin"
    stuck.write_text("x")
    (root / "b.txt").write_text("y")
    (root / "saves").mkdir()  # a kept tree sends the removal through the careful walk
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self == stuck:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = removal._rmtree_safely(root, keep=[root / "saves"])
    assert not (root / "b.txt").exists()
    assert stuck in [path for path, _ in result.leftovers]


def test_a_filesystem_without_flock_is_not_a_busy_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(process.paths, "state_dir", lambda: tmp_path)

    def no_flock(fd, op):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(process.fcntl, "flock", no_flock)
    lock = process.ProfileLock("game").acquire()
    lock.release()


def test_a_finished_update_records_its_version_before_dropping_the_marker(tmp_path, monkeypatch):
    # A crash between the two must leave "interrupted", never "complete at the old version".
    from _backend_helpers import make_context

    from nadare.backends import direct

    ctx = make_context(tmp_path, "direct-bd2", {"prefix": str(tmp_path / "pfx")})
    backend = direct.BrownDust2Backend(ctx)
    backend.install_dir().mkdir(parents=True)
    (backend.install_dir() / "BrownDust II.exe").write_bytes(b"MZ")
    backend._write_version_file("1.0", "bd2")
    backend._load_manifest = lambda: directdl.Plan(
        game_tag="bd2", version="2.0", exe="BrownDust II.exe"
    )
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: {"downloaded": 1, "skipped": 0})
    seen: list[bool] = []
    real = backend._record_synced_version

    def record(plan):
        seen.append(backend._install_marker_path().exists())
        real(plan)

    backend._record_synced_version = record
    backend._sync_direct()
    assert seen == [True]
    assert not backend._install_incomplete()
    assert backend._read_version_file()["version"] == "2.0"


@pytest.mark.parametrize("module", ["arknights", "direct"])
def test_every_direct_sync_records_before_it_drops_the_marker(module):
    import importlib
    import re

    source = Path(importlib.import_module(f"nadare.backends.{module}").__file__).read_text()
    assert re.search(r"self\._record_synced_version\(plan\)[^\n]*\n\s*marker\.unlink", source)
    assert not re.search(r"marker\.unlink\(missing_ok=True\)\n\s*self\._record_synced", source)


def test_strinova_repair_leaves_the_marker_to_the_sync():
    from nadare.backends import direct_strinova

    source = Path(direct_strinova.__file__).read_text(encoding="utf-8")
    assert "self._install_marker_path().unlink(" not in source


@pytest.mark.parametrize(
    ("module", "plain"),
    [
        ("nadare.core.download", 'temporary.write_text(json.dumps({"identity"'),
        ("nadare.backends.czn.update", "MANIFEST_CACHE.write_text("),
        ("nadare.backends.launcher", 'path.write_text(json.dumps(latest), encoding="utf-8")'),
    ],
)
def test_resume_and_cache_records_are_written_atomically(module, plain):
    import importlib

    source = Path(importlib.import_module(module).__file__).read_text(encoding="utf-8")
    assert plain not in source


def test_a_range_resume_record_is_written_through_the_shared_writer(tmp_path, writes):
    from nadare.core import download

    meta = tmp_path / "part.ranges.json"
    download._write_range_state(meta, "id", 4, 2, None)
    assert json.loads(meta.read_text()) == {"identity": "id", "spans": 4, "joined": 2}
    assert [p for p, _ in writes] == [meta]


def test_a_busy_folder_never_drops_the_other_syncs_marker(tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends import direct
    from nadare.core.backends import BackendError

    ctx = make_context(tmp_path, "direct-bd2", {"prefix": str(tmp_path / "pfx")})
    backend = direct.BrownDust2Backend(ctx)
    backend.install_dir().mkdir(parents=True)
    (backend.install_dir() / "BrownDust II.exe").write_bytes(b"MZ")
    backend._write_version_file("1.0", "bd2")
    backend._load_manifest = lambda: directdl.Plan(
        game_tag="bd2", version="2.0", exe="BrownDust II.exe"
    )

    def busy(*_a, **_k):
        backend._write_install_marker(("1.0", "2.0"))  # the other sync's marker
        raise directdl.InstallBusy("another install or update is already running")

    monkeypatch.setattr(directdl, "sync", busy)
    with pytest.raises(BackendError):
        backend._sync_direct()
    assert backend._install_marker_path().exists()
