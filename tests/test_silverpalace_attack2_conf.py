# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Round 2: the downgrade guard now reads the launcher's version file (#1979).

``_refuse_downgrade`` refuses a plan older than anything Nadare would install. Round 1
made it count ``SDKGamedata/Version/game.conf.dat`` too, so an update the launcher applied
is never written back. That file lives in the game folder, which the game, the player and an
old install can all write, so the guard must not be able to lock a game out of Nadare for
good, and must not go blind while an install is half finished.

"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.core import backends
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


def _backend(tmp_path, prefix, monkeypatch):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    return b


def _conf(backend, version: str):
    """A version file exactly as the publisher's launcher writes it."""
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(
        sp.game_conf_text(
            version, sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
        ),
        encoding="utf-8",
    )
    return conf


def _marker(backend):
    (backend.install_dir() / ".nadare-install-incomplete").write_text(
        "sync in progress\n", encoding="utf-8"
    )


# ------------------------------------------------ a stray version file locks the game out
@pytest.mark.parametrize("stale", ["1.0.5.0", "9999.0.0.0"])
def test_a_leftover_version_file_does_not_make_a_fresh_install_impossible(
    tmp_path, prefix, monkeypatch, stale
):
    """Install into a folder that still holds an old ``game.conf.dat``.

    The page offers Install (there is no executable, so the game is not installed), but the
    folder holds a version file — a copy of an old install, a backup put back, the launcher's
    own leftovers. ``_refuse_downgrade`` takes its version for an installed one (through the
    imported record, and again by reading the file itself) and refuses the plan, so Install
    never runs again; nothing on the page removes the file.
    """
    b = _backend(tmp_path, prefix, monkeypatch)
    _conf(b, stale)
    assert not (b.install_dir() / "SilverPalaceClient.exe").exists()
    b._refuse_downgrade("1.0.0.0")  # nothing installed, nothing to downgrade


# ------------------------------------- a half-finished sync hides a launcher's update
def test_an_interrupted_update_still_refuses_a_list_older_than_the_launchers(
    tmp_path, prefix, monkeypatch
):
    """Resume after the launcher patched past the version the interrupted update aimed at.

    Nadare leaves its marker when an update stops. Play still starts the launcher (Play does
    not refuse on the marker), the launcher updates the game, and the resume then writes the
    interrupted update's older list over the newer files: the guard returns early for any
    incomplete install, so the version file is never looked at.
    """
    b = _backend(tmp_path, prefix, monkeypatch)
    b._write_version_file("1.0.0.0", "silverpalace")
    _marker(b)
    _conf(b, "1.0.2.0")
    assert b._install_incomplete() is True
    with pytest.raises(BackendError, match="1.0.2.0"):
        b._refuse_downgrade("1.0.1.0")


# ------------------------------------------------------- the marker is Nadare's own file
def test_a_link_at_the_marker_is_not_an_interrupted_install(
    tmp_path, prefix, monkeypatch, tmp_path_factory
):
    """An install marker Nadare did not write must not switch off the checks.

    ``_install_incomplete`` asks ``is_file()``, which follows a link. A link planted at the
    marker path (the game can write this folder) makes every later check believe a sync is
    half done: status says the install is interrupted, Verify reports it incomplete and
    adoption stays off, while the guard above skips its version check.
    """
    outside = tmp_path_factory.mktemp("outside") / "planted"
    outside.write_text("not nadare's marker\n", encoding="utf-8")
    b = _backend(tmp_path, prefix, monkeypatch)
    (b.install_dir() / ".nadare-install-incomplete").symlink_to(outside)
    assert b._install_incomplete() is False


# ------------------------------------------------------------------------ held cases
def test_a_folder_the_launcher_installed_updates_to_a_newer_list(  # held
    tmp_path, prefix, monkeypatch
):
    # The import path: no Nadare record, the game's own file is the version. A newer list runs.
    b = _backend(tmp_path, prefix, monkeypatch)
    _conf(b, "1.0.0.0")
    assert (b._read_version_file() or {}).get("imported") is True
    b._refuse_downgrade("1.0.1.0")


def test_repair_stops_at_the_guard_before_it_touches_a_file(tmp_path, prefix, monkeypatch):  # held
    """The end-to-end shape the round-1 lifecycle test fakes away: Repair adopts, then refuses.

    ``test_repair_does_not_download_the_older_list_over_the_launchers_update`` replaces
    ``_sync_direct`` with a fake, so the real ``_refuse_downgrade`` never runs there. With the
    real sync path, Repair after a launcher update stops at the guard: the 45 GiB are not
    downloaded and no file is written. (The message says "try again later", so Repair is
    unavailable until the publisher's index catches up — that is the fix's trade-off.)
    """
    from nadare.core import directdl

    b = _backend(tmp_path, prefix, monkeypatch)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    b._write_version_file("1.0.0.0", "silverpalace")
    _conf(b, "1.0.1.0")
    monkeypatch.setattr(
        type(b),
        "_load_manifest",
        lambda self: directdl.Plan(game_tag="silverpalace", version="1.0.0.0", exe=sp.GAME_EXE),
    )
    monkeypatch.setattr(directdl, "sync", lambda *a, **k: pytest.fail("downloaded the older list"))
    with pytest.raises(BackendError, match="1.0.1.0"):
        b.repair()
    assert not (b.install_dir() / ".nadare-install-incomplete").exists()


def test_a_launcher_update_after_a_finished_sync_is_still_refused(  # held
    tmp_path, prefix, monkeypatch
):
    """The launcher's version wins over an older list."""
    b = _backend(tmp_path, prefix, monkeypatch)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    b._write_version_file("1.0.0.0", "silverpalace")
    _conf(b, "1.0.1.0")
    with pytest.raises(BackendError, match="1.0.1.0"):
        b._refuse_downgrade("1.0.0.0")


def test_the_same_version_is_not_a_downgrade(tmp_path, prefix, monkeypatch):  # held
    b = _backend(tmp_path, prefix, monkeypatch)
    b._write_version_file("1.0.1.0", "silverpalace")
    _conf(b, "1.0.1.0")
    b._refuse_downgrade("1.0.1.0")
    b._refuse_downgrade("1.0.2.0")


def test_an_unreadable_version_file_never_blocks_a_sync(tmp_path, prefix, monkeypatch):  # held
    # A newer launcher's form is left alone by Play; it must not block Update either.
    b = _backend(tmp_path, prefix, monkeypatch)
    b._write_version_file("1.0.0.0", "silverpalace")
    conf = b.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_bytes(b'{"gamePackageVersion":"9.9.9.9"}\nnot-the-digest')
    b._refuse_downgrade("1.0.0.0")
