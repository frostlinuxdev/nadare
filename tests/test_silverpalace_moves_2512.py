# SPDX-License-Identifier: GPL-3.0-or-later
"""Silver Palace moves unchanged files between versioned pack folders."""

import threading

import pytest
from test_directdl_prune import md5, server  # noqa: F401

from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import silverpalace as sp

OLD = sp.GAME_PACKS_DIR + "old/chunk.pak"
NEW = sp.GAME_PACKS_DIR + "next/chunk.pak"
BODY = b"same pack"


@pytest.fixture
def move(tmp_path, server):  # noqa: F811
    srv = server({"/next": BODY})
    old = tmp_path / OLD
    old.parent.mkdir(parents=True)
    old.write_bytes(BODY)
    before = dd.RemoteFile(OLD, srv.url + "/old", len(BODY), md5=md5(BODY))
    after = dd.RemoteFile(NEW, srv.url + "/next", len(BODY), md5=md5(BODY))
    dd.sync(dd.Plan(sp.GAME_TAG, "1", files=(before,), prune_files=True), tmp_path)
    plan = dd.Plan(sp.GAME_TAG, "2", files=(after,), prune_files=True)
    return srv, plan, old, tmp_path / NEW


@pytest.mark.parametrize("existing", [False, True])
def test_verified_copy_precedes_normal_pruning(move, tmp_path, monkeypatch, existing):
    srv, plan, old, new = move
    if existing:
        new.parent.mkdir(parents=True)
        new.write_bytes(b"old bytes")
    changed = threading.Event()
    prune = dd._prune_dropped_members

    def checked(*args, **kwargs):
        assert changed.is_set()
        assert old.read_bytes() == new.read_bytes() == BODY
        assert not new.samefile(old)
        return prune(*args, **kwargs)

    monkeypatch.setattr(dd, "_prune_dropped_members", checked)
    result = dd.sync(plan, tmp_path, changed=changed)
    assert srv.requests == [] and result.fetched_bytes == 0
    assert result == {"downloaded": 0, "skipped": 1}
    assert not old.exists() and new.read_bytes() == BODY


def test_wrong_checksum_is_downloaded_and_modified_original_kept(move, tmp_path, monkeypatch):
    srv, plan, old, new = move
    old.write_bytes(b"bad bytes")
    verify = dd._verify_remote
    checked = []

    def observe(path, *args, **kw):
        if path.is_file() and path.read_bytes() == b"bad bytes":
            checked.append(path)
        return verify(path, *args, **kw)

    monkeypatch.setattr(dd, "_verify_remote", observe)
    dd.sync(plan, tmp_path)
    assert checked and checked[0] not in (old, new)
    assert srv.requests == ["/next"]
    assert old.read_bytes() == b"bad bytes" and new.read_bytes() == BODY


def test_cancel_before_publication_keeps_both_originals_and_restart_reuses(
    move, tmp_path, monkeypatch
):
    srv, plan, old, new = move
    new.parent.mkdir(parents=True)
    new.write_bytes(b"earlier")
    cancel = Cancel()
    verify = dd._verify_remote

    def stop(path, *args, **kw):
        valid = verify(path, *args, **kw)
        if valid and path not in (new, old):
            cancel.cancel()
        return valid

    with monkeypatch.context() as patch:
        patch.setattr(dd, "_verify_remote", stop)
        with pytest.raises(Cancelled):
            dd.sync(plan, tmp_path, cancel=cancel)
    assert old.read_bytes() == BODY and new.read_bytes() == b"earlier"
    dd.sync(plan, tmp_path)
    assert new.read_bytes() == BODY and not old.exists()
    assert srv.requests == []


def test_link_in_source_folder_is_never_used(move, tmp_path):
    srv, plan, old, new = move
    elsewhere = tmp_path / "other"
    old.parent.rename(elsewhere)
    old.parent.symlink_to(elsewhere, target_is_directory=True)
    dd.sync(plan, tmp_path)
    assert srv.requests == ["/next"]
    assert new.read_bytes() == (elsewhere / old.name).read_bytes() == BODY


@pytest.mark.parametrize("room", [False, True])
def test_resume_only_stages_a_full_copy_with_space(move, tmp_path, monkeypatch, room):
    srv, plan, old, new = move
    new.parent.mkdir(parents=True)
    part = new.with_suffix(".pak.part")
    part.write_bytes(BODY[:-2])
    free = len(BODY) * 2 if room else len(BODY) - 1
    monkeypatch.setattr(dd.diskspace, "free_bytes", lambda _: free)
    result = dd.sync(plan, tmp_path)
    assert srv.requests == ([] if room else ["/next"])
    assert result.fetched_bytes == (0 if room else 2)
    assert new.read_bytes() == BODY and not part.exists() and not old.exists()
