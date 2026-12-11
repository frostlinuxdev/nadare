# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Round 2: Update/Repair adopt the launcher's version inside their own operation (#1979).

``own_operation=True`` tells ``_launcher_busy`` that the operation lock it sees is the one
the caller holds. ``update()`` then decides what to do with the adopted version. These tests
attack both: what the flag lets through, and what ``update()`` does once adoption happened.

"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.core import backends, directdl, process
from nadare.core.backends import BackendError, BackendNotInstalled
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
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    b.info = lambda *_a, **_k: None
    return b


def _launcher_updated(backend, version="1.0.1.0"):
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(
        sp.game_conf_text(
            version, sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
        ),
        encoding="utf-8",
    )
    return conf


def _plan(version: str):
    return directdl.Plan(game_tag="silverpalace", version=version, exe=sp.GAME_EXE)


# ------------------------------------- the flag cannot tell its own lock from another one
@pytest.mark.xfail(
    strict=True,
    reason="known: unreachable, the GUI and CLI hold the profile lock before update()",
)
def test_another_nadare_operation_blocks_the_adoption_in_update(backend, monkeypatch):
    """``own_operation=True`` skips the operation-lock check outright, not "if it is mine".

    The lock probe cannot say who holds it, so with the flag set a lock held by another
    Nadare (another build's Flatpak/AppImage profile lock, or any caller that does not take
    the lock itself) reads as "mine". Adoption then writes the version record and the
    published cache while that other operation is mid-sync; when it finishes it records its
    own, older list, and the launcher's version is gone from the record while the files on
    disk are newer.
    """
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    monkeypatch.setattr(type(backend), "_read_latest", lambda self: {"version": "1.0.1.0"})
    monkeypatch.setattr(type(backend), "_sync_direct", lambda self: pytest.fail("synced"))
    lock = process.OperationLock(backend.ctx.name)
    lock.acquire()
    try:
        backend.update()
    finally:
        lock.release()
    assert backend._read_version_file()["version"] == "1.0.0.0", (
        "an operation another holder started was treated as this caller's own"
    )


def test_adoption_waits_for_a_sync_that_already_holds_the_install_lock(backend):  # held
    # held: the direct download lock is taken before anything is written, so a half-done
    # sync in another build (a separate state dir) still blocks the adoption.
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    with directdl.install_lock(backend.install_dir()):
        assert backend._adopt_launcher_version(own_operation=True) is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


def test_adoption_inside_an_operation_still_waits_for_the_launcher(backend, monkeypatch):  # held
    # The flag only excuses the operation lock; a launcher may still be patching.
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    assert backend._adopt_launcher_version(own_operation=True) is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


# ------------------------------------------------- update() after the adoption happened
def test_update_at_the_published_version_says_nothing_to_do(backend, monkeypatch):  # held
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    backend._write_latest("1.0.1.0")
    monkeypatch.setattr(type(backend), "_sync_direct", lambda self: pytest.fail("synced"))
    backend.update()
    assert backend._read_version_file()["version"] == "1.0.1.0"
    assert backend._read_latest()["version"] == "1.0.1.0"


def test_update_with_no_published_cache_refuses_the_older_list(backend, monkeypatch):  # held
    # No cache at all: the sync's guard has the last word, and it refuses before any write.
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    monkeypatch.setattr(type(backend), "_load_manifest", lambda self: _plan("1.0.0.0"))
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: pytest.fail("downloaded"))
    with pytest.raises(BackendError, match="1.0.1.0"):
        backend.update()
    assert not (backend.install_dir() / ".nadare-install-incomplete").exists()


def test_update_with_a_corrupt_published_cache_refuses_the_older_list(backend, monkeypatch):  # held
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    latest = backend._latest_path()
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(type(backend), "_load_manifest", lambda self: _plan("1.0.0.0"))
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: pytest.fail("downloaded"))
    with pytest.raises(BackendError, match="1.0.1.0"):
        backend.update()


def test_update_does_not_record_a_version_for_a_folder_that_is_not_installed(backend):
    """The game's program is gone, so the page offers Install; Update must not write first.

    ``update()`` adopts before ``super().update()`` looks for the executable. The record and
    the published cache are moved to the launcher's version, the call then fails with "not
    installed" — and the next Install is refused, because the published list is now older
    than the record. Nothing on the page undoes that.
    """
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    (backend.install_dir() / "SilverPalaceClient.exe").unlink()
    with pytest.raises(BackendNotInstalled):
        backend.update()
    assert backend._read_version_file()["version"] == "1.0.0.0", (
        "a version was recorded for a folder Nadare does not consider installed"
    )


def test_the_install_a_failed_update_recorded_is_then_refused(backend):
    """What that write costs: Install is now "a downgrade" and nothing in the UI clears it."""
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    (backend.install_dir() / "SilverPalaceClient.exe").unlink()
    with pytest.raises(BackendNotInstalled):
        backend.update()
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"
    backend._refuse_downgrade("1.0.0.0")
