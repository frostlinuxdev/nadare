# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hostile lifecycles for the Silver Palace backend (#1979).

The publisher's launcher may update the game itself while Nadare is not looking, so the
recorded version, the game's own version file and the published list can disagree. Nadare
must never take the files back to an older list, and the watcher must close the launcher
exactly once the game has stayed gone.

A test that fails here documents a bug in the current code, not a mistake in the test.
"""

from __future__ import annotations

import threading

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


@pytest.fixture
def backend(tmp_path, prefix, monkeypatch):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    return b


class _SyncStarted(Exception):
    """Raised by the fake sync so a test can look at what it would have installed."""


def _launcher_updated(backend, version="1.0.1.0"):
    """Write the version file exactly as the publisher's launcher does after a patch."""
    win = sp.windows_path(backend.prefix(), backend.install_dir())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(sp.game_conf_text(version, win, "2026-12-11"), encoding="utf-8")
    return conf


def _published(backend, monkeypatch, version):
    monkeypatch.setattr(type(backend), "_read_latest", lambda self: {"version": version})


# ------------------------------------------------------- a launcher update is never undone
def test_update_under_the_operation_lock_still_records_the_launchers_version(backend, monkeypatch):
    """Update runs with the profile's operation lock held; that must not hide the update.

    ``_launcher_busy`` counts a running Nadare operation as busy, so the adoption at the top
    of ``update()`` never runs in the app. The update then downloads the published list,
    which is older than the files the launcher just wrote (#1979 says it must not).
    """
    from nadare.core import process

    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    _published(backend, monkeypatch, "1.0.0.0")
    seen: list[str | None] = []

    def fake_sync(self):
        seen.append(self._installed_version())
        raise _SyncStarted

    monkeypatch.setattr(type(backend), "_sync_direct", fake_sync)
    lock = process.OperationLock(backend.ctx.name)
    lock.acquire()
    try:
        try:
            backend.update()
        except _SyncStarted:
            pytest.fail(
                "update started downloading the older list while the game folder says "
                f"{sp.read_game_version(backend.install_dir())}; the record is {seen[-1]!r}"
            )
    finally:
        lock.release()
    assert seen == []
    assert backend._read_version_file()["version"] == "1.0.1.0"


def test_repair_does_not_download_the_older_list_over_the_launchers_update(backend, monkeypatch):
    """Repair writes files too, and it never adopts the launcher's version first."""
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    _published(backend, monkeypatch, "1.0.0.0")
    seen: list[str | None] = []

    def fake_sync(self):
        seen.append(self._installed_version())
        raise _SyncStarted

    monkeypatch.setattr(type(backend), "_sync_direct", fake_sync)
    with pytest.raises(_SyncStarted):
        backend.repair()
    assert seen == ["1.0.1.0"], (
        "repair would re-download the older published list over the launcher's update; "
        f"it still believes the install is {seen[-1]!r}"
    )


def test_the_downgrade_guard_counts_the_version_the_launcher_installed(backend):
    """The guard every sync runs reads only Nadare's record.

    After a launcher patch the record is behind the game's own file, so the guard lets the
    older list through: install, update and repair all write the old files back.
    """
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    with pytest.raises(BackendError, match="1.0.1.0"):
        backend._refuse_downgrade("1.0.0.0")


def test_a_failed_cache_write_still_reports_the_recorded_version(backend, monkeypatch):
    """The record is written first; a failed cache write must not report "nothing changed"."""
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)

    def boom(self, version):
        raise OSError("read-only cache")

    monkeypatch.setattr(type(backend), "_move_latest_forward", boom)
    assert backend._adopt_launcher_version() == "1.0.1.0"
    assert backend._read_version_file()["version"] == "1.0.1.0"


# ------------------------------------------------------------- a check during a patch
def test_verify_also_waits_for_another_windows_launcher(backend, monkeypatch):
    """Another Flatpak window's launcher is invisible to the scan but patches the same files.

    Update and Repair refuse for it (``launcher_guard._refuse_if_running``); Verify does not,
    so it reports the files the launcher is replacing as damaged.
    """
    from nadare.backends.direct import DirectBackend

    monkeypatch.setattr(type(backend), "_running_elsewhere", lambda self: True)
    monkeypatch.setattr(
        DirectBackend,
        "verify",
        lambda self, quick=False: pytest.fail(
            "checked the files while another window's launcher may be patching them"
        ),
    )
    with pytest.raises(BackendError, match="Close the Silver Palace launcher"):
        backend.verify()


def test_update_and_repair_refuse_while_the_launcher_runs(backend, monkeypatch, prefix):
    # held: the guard holds for the whole operation, not only at the guard's own entry.
    _launcher_updated(backend)
    backend._write_version_file("1.0.0.0", "silverpalace")
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    for call in (backend.update, backend.repair):
        with pytest.raises(BackendError, match="Close the Silver Palace launcher"):
            call()
    assert backend._read_version_file()["version"] == "1.0.0.0"
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


# ---------------------------------------------------------------- adoption bookkeeping
def test_a_launcher_made_install_keeps_reading_the_games_own_version(backend):
    # held: with no Nadare record, the game's own file is the record, so nothing moves and the
    # version still follows the launcher. (It never gains a Nadare record; see the report.)
    _launcher_updated(backend, "1.0.0.0")
    assert backend._read_version_file()["imported"] is True
    _launcher_updated(backend, "1.0.1.0")
    assert backend._adopt_launcher_version() is None
    record = backend._read_version_file()
    assert record["version"] == "1.0.1.0" and record["imported"] is True


def test_adoption_drops_the_old_launch_arguments(backend):
    # held: the server's arguments belonged to the version the launcher replaced.
    backend._write_version_file("1.0.0.0", "silverpalace", {"launch_args": ["-X=1"]})
    _launcher_updated(backend)
    assert backend._adopt_launcher_version() == "1.0.1.0"
    assert backend.launch_extra_args() == []


def test_adoption_is_skipped_when_the_file_changes_while_it_waits(backend, monkeypatch):
    # held: the second read under the install lock decides; a patch in between wins.
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend, "1.0.1.0")
    answers = iter(["1.0.1.0", "1.0.2.0"])
    monkeypatch.setattr(type(backend), "_launcher_version_ahead", lambda self: next(answers))
    assert backend._adopt_launcher_version() is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


def test_nothing_is_adopted_while_the_install_is_incomplete(backend):
    # held: a half-finished sync has no trustworthy version to compare with.
    backend._write_version_file("1.0.0.0", "silverpalace")
    (backend.install_dir() / ".nadare-install-incomplete").write_text(
        "sync in progress\n", encoding="utf-8"
    )
    _launcher_updated(backend)
    assert backend._adopt_launcher_version() is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


@pytest.mark.parametrize(
    ("recorded", "found"), [("1.0.9.0", "1.0.10.0"), ("01.0", "1.0.1"), ("1.0", "1.0.0.0")]
)
def test_versions_are_compared_as_numbers_not_text(backend, recorded, found):
    # held: 1.0.10.0 is newer than 1.0.9.0; a leading zero and a missing part are not newer.
    from nadare.core.strinova_launcher import version_key

    backend._write_version_file(recorded, "silverpalace")
    _launcher_updated(backend, found)
    expected = found if version_key(found) > version_key(recorded) else None
    assert backend._adopt_launcher_version() == expected


def test_a_launcher_version_newer_than_the_index_moves_the_published_cache(backend):
    # held: the page must not keep offering an older list once the files are newer.
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._write_latest("1.0.1.0")
    _launcher_updated(backend, "1.0.9.0")
    assert backend._adopt_launcher_version() == "1.0.9.0"
    assert backend._read_latest()["version"] == "1.0.9.0"


def test_a_second_play_while_the_launcher_patches_keeps_its_version_file(
    backend, monkeypatch, prefix
):
    # held: Play twice while the launcher patches must not write the older recorded version.
    from nadare.core import silverpalace_launcher as spl

    def ensure(pfx, **_kw):
        exe = spl.launcher_path(pfx)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    backend._write_version_file("1.0.0.0", "silverpalace")
    conf = _launcher_updated(backend)
    before = conf.read_bytes()
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    backend._direct_argv(backend.direct_target())
    assert conf.read_bytes() == before
    assert backend._read_version_file()["version"] == "1.0.0.0"


# ---------------------------------------------------------------- the launcher watcher
def _watch(backend, monkeypatch, steps):
    """Run ``_watch_game_process`` over scripted polls: ``[(clock_jump, pids), ...]``."""
    from nadare.backends.winegame_parts import launching

    stopped: list[bool] = []
    events: list[object] = []
    monkeypatch.setattr(backend, "stop", lambda: stopped.append(True))
    monkeypatch.setattr(backend, "info", lambda *args, **kwargs: None)
    backend.ctx.emit = lambda event: events.append(event)
    polls = iter([pids for _jump, pids in steps])
    monkeypatch.setattr(launching, "scan_pids", lambda query: next(polls, []))
    now = [0.0]
    monkeypatch.setattr(launching.time, "monotonic", lambda: now[0])

    class _Done:
        index = 0

        def wait(self, interval):
            if self.index >= len(steps):
                return True
            now[0] += steps[self.index][0]
            self.index += 1
            return False

    closed = threading.Event()
    backend._watch_game_process(_Done(), closed)
    return stopped, events, closed


def test_the_launcher_closes_only_after_the_game_stays_gone_for_the_grace(backend, monkeypatch):
    # held: 27 s gone is not enough; a launcher patch may still restart the game.
    grace = backend.game_closed_grace_seconds
    steps = [(1.0, [1])] + [(1.0, [])] * int(grace - 3)
    stopped, _events, closed = _watch(backend, monkeypatch, steps)
    assert stopped == [] and not closed.is_set()


def test_the_launcher_is_closed_once_the_game_has_stayed_gone(backend, monkeypatch):
    # held: the shipped behaviour: one close, then the watcher reports it.
    grace = backend.game_closed_grace_seconds
    steps = [(1.0, [1])] + [(1.0, [])] * int(grace) + [(1.0, [])]
    stopped, _events, closed = _watch(backend, monkeypatch, steps)
    assert stopped == [True] and closed.is_set()


def test_a_clock_jump_forward_closes_at_once_a_jump_back_never_does(backend, monkeypatch):
    # held: the grace is a duration, not a count of polls; a backwards clock only delays it.
    steps = [(1.0, [1]), (1.0, []), (-50.0, []), (1000.0, [])]
    stopped, _events, closed = _watch(backend, monkeypatch, steps)
    assert stopped == [True] and closed.is_set()


def test_a_flapping_game_keeps_the_launcher_open(backend, monkeypatch):
    # held: the game coming back is what the grace exists for (a launcher patch restarts it).
    steps = [(1.0, [1])] + [(1.0, [1]), (1.0, [])] * 100
    stopped, _events, _closed = _watch(backend, monkeypatch, steps)
    assert stopped == []


def test_the_launcher_stays_open_when_the_game_never_starts(backend, monkeypatch):
    # held: a launcher that never reaches Start Game (a sign-in, a download) is not closed.
    stopped, events, _closed = _watch(backend, monkeypatch, [(1.0, [])] * 10)
    assert stopped == []
    assert not [e for e in events if getattr(e, "kind", "") == "game_running"]


def test_the_grace_sees_a_process_whose_name_differs_only_in_case(backend, tmp_path, monkeypatch):
    # held: Windows names are case-insensitive, and Wine reports what the binary says.
    from nadare.backends import wine

    root = tmp_path / "proc"
    entry = root / "43"
    entry.mkdir(parents=True)
    argv = ["/prefix/drive_c/Games/Silver Palace/SilverPalaceClient-Win64-Shipping.EXE"]
    (entry / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")
    (entry / "environ").write_bytes(
        f"WINEPREFIX={backend.prefix()}".encode() + b"\0"
    )
    monkeypatch.setattr(wine, "_own_pid", lambda: -1)
    assert wine.scan_pids(backend._started_query(), proc_root=root) == [43]
