# SPDX-License-Identifier: GPL-3.0-or-later
"""The tidy-up reads Kuro's patch lists before it takes the game's lock (#1853).

The lists come over the network with retries. Fetched under the operation lock, a slow CDN held
Play and Update up for the whole retry budget. The lists are now read first, through a cache that
remembers each answer (a failure too); under the lock the disk is scanned again with that cache, so
the files removed are the ones on disk then, and no request is made while the lock is held.
"""

from __future__ import annotations

import json

import pytest
from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import directdl as dd
from nadare.core import kuropatch, process

LIST = "https://cdn.example/old/index.json"
EXTRA = {
    kuropatch.EXTRA_KEY: {
        "root": "https://cdn.example/",
        "packs": {"": [{"indexFile": "old/index.json", "version": "3.7.0"}]},
    }
}


@pytest.fixture()
def wuwa(tmp_path, monkeypatch):
    ctx = make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    backend = direct.WutheringWavesBackend(ctx)
    root = backend.install_dir()
    (root / "Client").mkdir(parents=True)
    (root / "Client" / "dead.pak").write_bytes(b"retired")
    backend._write_version_file("3.8.0", "wuwa")
    plan = dd.Plan(game_tag="wuwa", version="3.8.0", extra=EXTRA)
    backend._load_manifest = lambda: plan
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    fetched = []

    def fetch(url, headers=None):
        probe = process.OperationLock(backend.ctx.name)
        try:
            probe.acquire()
        except process.ProfileLockError:
            fetched.append((url, "locked"))
        else:
            probe.release()
            fetched.append((url, "free"))
        return json.dumps({"deleteFiles": ["Client/dead.pak"]}).encode()

    monkeypatch.setattr(backend, "_patch_fetch", fetch)
    return backend, root, fetched


def test_patch_lists_are_fetched_once_and_never_under_the_lock(wuwa):
    backend, root, fetched = wuwa
    backend._tidy_retired_once()
    assert not (root / "Client" / "dead.pak").exists()
    assert fetched == [(LIST, "free")]


def test_the_disk_is_read_again_under_the_lock(wuwa, monkeypatch):
    backend, root, fetched = wuwa
    real_acquire = process.OperationLock.acquire

    def acquire(self, *args, **kwargs):
        # The player removes the file between the early read and the lock: nothing to delete.
        (root / "Client" / "dead.pak").unlink(missing_ok=True)
        return real_acquire(self, *args, **kwargs)

    deleted = []
    monkeypatch.setattr(process.OperationLock, "acquire", acquire)
    monkeypatch.setattr(
        kuropatch, "delete_retired", lambda root, names: deleted.append(names) or len(names)
    )
    backend._tidy_retired_once()
    assert deleted == []


def test_a_held_lock_postpones_without_a_second_fetch(wuwa):
    backend, root, fetched = wuwa
    lock = process.OperationLock(backend.ctx.name)
    lock.acquire()
    try:
        backend._tidy_retired_once()
    finally:
        lock.release()
    assert (root / "Client" / "dead.pak").exists()
    assert [url for url, _ in fetched] == [LIST]


def test_an_unreadable_list_is_not_fetched_again_under_the_lock(wuwa, monkeypatch):
    backend, root, fetched = wuwa
    calls = []

    def broken(url, headers=None):
        calls.append(url)
        raise dd.DirectError("patch list unreachable")

    monkeypatch.setattr(backend, "_patch_fetch", broken)
    backend._tidy_retired_once()
    assert calls == [LIST]
    assert (root / "Client" / "dead.pak").exists()


# ---- the cache ----------------------------------------------------------------------------------
def test_cached_fetch_asks_once_per_url():
    calls = []
    fetch = kuropatch.CachedFetch(lambda url, headers=None: calls.append(url) or url.encode())
    assert fetch("https://a/1") == b"https://a/1"
    assert fetch("https://a/1", None) == b"https://a/1"
    assert fetch("https://a/2") == b"https://a/2"
    assert calls == ["https://a/1", "https://a/2"]


def test_cached_fetch_remembers_a_failure():
    calls = []

    def broken(url, headers=None):
        calls.append(url)
        raise dd.DirectError("down")

    fetch = kuropatch.CachedFetch(broken)
    for _ in range(2):
        with pytest.raises(dd.DirectError, match="down"):
            fetch("https://a/1")
    assert calls == ["https://a/1"]


def test_cached_fetch_does_not_remember_a_stop():
    from nadare.core.events import Cancelled

    calls = []

    def stopped(url, headers=None):
        calls.append(url)
        raise Cancelled()

    fetch = kuropatch.CachedFetch(stopped)
    for _ in range(2):
        with pytest.raises(Cancelled):
            fetch("https://a/1")
    assert len(calls) == 2
