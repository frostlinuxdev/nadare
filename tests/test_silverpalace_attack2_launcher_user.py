# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A real user clicking around inside the Silver Palace launcher (#1979).

Round 1 attacked the files on their own (hostile links, FIFOs, bad hashes, 7-Zip
payloads). This file attacks what a person does between and during Nadare's
operations: picking another game folder in the launcher's settings, letting the
launcher install a second copy, getting a hotfix version from it, moving the game
folder, updating the launcher itself, uninstalling it from inside Wine, leaving it
open, and pressing Nadare's buttons while it is open.

Each test encodes what SHOULD happen. A test that fails on this commit is a bug
found by the attack; a test that passes is marked ``# held``.

Everything Windows-side is faked: the launcher only writes files in the tests, and
the process scan is monkeypatched (no Wine, no network).
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import backends
from nadare.core import silverpalace_launcher as spl
from nadare.core.backends import BackendError
from nadare.core.sources import silverpalace as sp

KIND = "direct-silverpalace"
APP = "SilverPalaceLauncherGlobal.exe"
PINNED = "1.2.8.2345"
NEWER = "1.2.9.2400"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("SILVERPALACE_MANIFEST_INDEX", raising=False)
    monkeypatch.delenv("NADARE_SILVERPALACE", raising=False)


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
    # No launcher runs on the test host; a /proc scan is not these tests' subject.
    monkeypatch.setattr(type(b), "_launcher_running", lambda self: False)
    return b


# --------------------------------------------------------------------------- helpers
def _entries(path: Path) -> list[dict]:
    line, digest = path.read_text(encoding="utf-8").split("\n")[:2]
    assert hashlib.sha256(line.encode("utf-8")).hexdigest() == digest.strip().lower()
    return json.loads(line)


def _launcher_binding(prefix: Path, windows_folder: str) -> Path:
    """The binding exactly as the launcher writes it: one JSON line and its SHA-256."""
    line = json.dumps([{"SilverPalacerPath": windows_folder, "version": 1}], separators=(",", ":"))
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line + "\n" + hashlib.sha256(line.encode()).hexdigest(), encoding="utf-8")
    return path


def _tree(folder: Path) -> dict[str, bytes]:
    """Every file under ``folder`` by relative name, so a test can prove nothing moved."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _fake_launcher(monkeypatch, prefix) -> Path:
    exe = spl.launcher_path(prefix)

    def ensure(pfx, **_kw):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    return exe


def _launcher_wrote_version(backend, version: str) -> Path:
    """The launcher's own version file, written the way the launcher leaves it."""
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(
        sp.game_conf_text(
            version, sp.windows_path(backend.prefix(), backend.install_dir()), "2026-12-11"
        ),
        encoding="utf-8",
    )
    return conf


def _payload(out: Path) -> None:
    (out / PINNED).mkdir(parents=True)
    (out / PINNED / APP).write_bytes(b"app")
    (out / "Launcher.exe").write_bytes(b"stub")


def _ensure(prefix, tmp_path, payload=_payload, download=None, run=None):
    """``ensure_launcher`` with the download and 7-Zip faked."""
    downloads: list[str] = []

    def fake_download(url, dest):
        downloads.append(url)
        Path(dest).write_bytes(b"installer")

    def fake_run(argv, **_kw):
        out = Path(next(a for a in argv if a.startswith("-o"))[2:])
        payload(out)

        class R:
            returncode = 0
            stderr = ""

        return R()

    exe = spl.ensure_launcher(
        prefix,
        data_dir=tmp_path / "data",
        download=download or fake_download,
        which=lambda name: "/usr/bin/7z",
        pin_check=lambda path: None,
        pin_require=lambda url: None,
        resolve_url=lambda: "https://cdn.elementagames.com/SilverPalace.exe",
        run=run or fake_run,
    )
    return exe, downloads


# --------------------------------------- 1. the user picks another folder in settings
@pytest.mark.parametrize(
    "chosen",
    [
        "C:/Games/Silver Palace (launcher copy)",
        "D:/Spiele/Silver Palace",
        "Z:\\mnt\\games\\silver palace",
    ],
)
def test_play_takes_the_binding_back_to_nadare_folder(backend, monkeypatch, prefix, chosen):
    # held: whatever folder the user picks in the launcher, Play points the launcher at
    # Nadare's own install again before it starts, so Start Game plays the version Nadare
    # tracks instead of a folder it cannot update.
    _fake_launcher(monkeypatch, prefix)
    _launcher_binding(prefix, chosen)
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    assert _entries(spl.binding_path(prefix)) == [
        {"SilverPalacerPath": sp.windows_path(prefix, backend.install_dir()), "version": 1}
    ]


def test_play_changes_nothing_in_the_folder_the_user_chose(backend, monkeypatch, prefix):
    # held: taking the binding back must not delete or write anything in the other folder
    # (the user may have a working copy or unrelated files there).
    _fake_launcher(monkeypatch, prefix)
    chosen = prefix / "drive_c" / "Games" / "Silver Palace (launcher copy)"
    conf = chosen / "SDKGamedata" / "Version" / "game.conf.dat"
    conf.parent.mkdir(parents=True)
    conf.write_text(
        sp.game_conf_text("9.9.9.9", "C:\\Games\\Silver Palace (launcher copy)", "2026-12-01"),
        encoding="utf-8",
    )
    (chosen / "SilverPalaceClient.exe").write_bytes(b"copy")
    before = _tree(chosen)
    _launcher_binding(prefix, "C:/Games/Silver Palace (launcher copy)")
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    assert _tree(chosen) == before
    # Nadare also did not adopt the other copy's version for its own record.
    assert backend._read_version_file()["version"] == "1.0.0.0"
    assert sp.read_game_version(backend.install_dir()) == "1.0.0.0"


@pytest.mark.parametrize(
    "spelling",
    [
        "slashes",
        "upper",
        "trailing-backslash",
    ],
)
def test_the_launchers_own_spelling_of_nadare_folder_is_left_alone(prefix, tmp_path, spelling):
    # held: the launcher writes the path its own way (forward slashes, upper-case drive,
    # trailing separator). None of those is another folder, so Play does not rewrite it.
    game = tmp_path / "game"
    windows = sp.windows_path(prefix, game)
    written = {
        "slashes": windows.replace("\\", "/"),
        "upper": windows.upper(),
        "trailing-backslash": windows + "\\",
    }[spelling]
    path = _launcher_binding(prefix, written)
    before = path.read_bytes()
    assert spl.write_binding(prefix, game) is False
    assert path.read_bytes() == before


# ------------------------- 2. the launcher installs a second copy into a new folder
def test_a_copy_the_launcher_installed_elsewhere_is_not_mistaken_for_the_install(
    backend, monkeypatch, prefix
):
    # held: the launcher's own Download/Install writes a full copy in a new folder and
    # rebinds to it. Nadare's record still names its own folder, and Play must go back to
    # it (the version Nadare can check and update), leaving the launcher's copy untouched.
    _fake_launcher(monkeypatch, prefix)
    other = prefix / "drive_c" / "Games" / "SilverPalace"
    conf = other / "SDKGamedata" / "Version" / "game.conf.dat"
    conf.parent.mkdir(parents=True)
    conf.write_text(
        sp.game_conf_text("9.9.9.9", "C:\\Games\\SilverPalace", "2026-12-11"),
        encoding="utf-8",
    )
    (other / "SilverPalaceClient.exe").write_bytes(b"copy")
    before = _tree(other)
    _launcher_binding(prefix, "C:/Games/SilverPalace")
    backend._write_version_file("1.0.0.0", "silverpalace")
    argv = backend._direct_argv(backend.direct_target())
    assert argv[0].endswith(spl.LAUNCHER_EXE)
    assert _entries(spl.binding_path(prefix))[0]["SilverPalacerPath"] == sp.windows_path(
        prefix, backend.install_dir()
    )
    assert _tree(other) == before
    assert backend._read_version_file()["version"] == "1.0.0.0"


# ------------------------------- 3. the launcher's Repair rewrites game.conf.dat
@pytest.mark.parametrize(
    "found",
    ["1.2.9.0-hotfix", "1.2.9.0+build7", "1.2.9.0 (hotfix)"],
)
def test_a_hotfix_version_does_not_blind_the_downgrade_guard(backend, monkeypatch, found):
    """An unreadable version string must not let an older list overwrite the files.

    The launcher's Repair installed a hotfix and wrote its version as
    ``1.2.9.0-hotfix``. ``read_game_version`` only accepts dotted numbers, so the extra
    check in ``_refuse_downgrade`` sees no version at all and lets the older published
    list (1.2.8.0) through: Update and Repair then write 1.2.8.0 files over the hotfix,
    which is exactly the "never take the launcher's update back" promise (#1979).
    """
    backend._write_version_file("1.2.8.0", "silverpalace")
    _launcher_wrote_version(backend, found)
    with pytest.raises(BackendError, match="launcher"):
        backend._refuse_downgrade("1.2.8.0")


def test_a_readable_launcher_version_older_than_the_list_is_refused(backend):
    # held: when the launcher's version is readable, the guard catches a published list
    # that is older than the files the launcher installed.
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_wrote_version(backend, "1.0.2.0")
    with pytest.raises(BackendError, match="1.0.2.0"):
        backend._refuse_downgrade("1.0.1.0")


def test_play_writes_the_record_version_over_a_rolled_back_file(backend, monkeypatch, prefix):
    # held (the shipped rule): after a publisher rollback the launcher's file is lower than
    # Nadare's record and readable, so Play writes the record back: the launcher then
    # patches forward instead of starting files of an unknown age.
    # UNSURE: this same rule may tell the launcher the install is newer than it is.
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.1.0", "silverpalace")
    _launcher_wrote_version(backend, "1.0.0.0")
    backend._direct_argv(backend.direct_target())
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


# --------------------------------- 4. the user moves the game folder, launcher open
def test_the_launcher_exit_after_the_folder_moved_records_nothing(backend, tmp_path):
    # held: adoption at launcher exit must survive a game folder that is no longer there
    # (the user moved it while the launcher was open), and Play afterwards says the game
    # is missing instead of recreating the folder or writing a record into the moved one.
    backend._write_version_file("1.0.0.0", "silverpalace")
    moved = tmp_path / "game-moved"
    backend.install_dir().rename(moved)
    before = _tree(moved)
    assert backend._adopt_after_launcher_exit() is None
    with pytest.raises(BackendError, match="game executable not found"):
        backend.launch()
    # Nothing is recreated at the recorded path and the moved folder is left as it is
    # (its own record and version file moved with it).
    assert not backend.install_dir().exists()
    assert _tree(moved) == before
    assert (moved / ".nadare-version.json").is_file()


# --------------------------------------------- 5. the launcher updates itself
def test_a_launcher_that_updated_itself_is_not_put_back(prefix, tmp_path):
    # held: a new versioned folder next to the old one and a replaced Launcher.exe are the
    # launcher's own update; Nadare must not reinstall the pinned payload over it.
    directory = spl.launcher_dir(prefix)
    (directory / PINNED).mkdir(parents=True)
    (directory / PINNED / APP).write_bytes(b"old-app")
    (directory / NEWER).mkdir()
    (directory / NEWER / APP).write_bytes(b"new-app")
    (directory / "Launcher.exe").write_bytes(b"new-stub")
    exe, downloads = _ensure(prefix, tmp_path, download=lambda *a: pytest.fail("downloaded"))
    assert downloads == [] and exe.read_bytes() == b"new-stub"
    assert (directory / NEWER / APP).read_bytes() == b"new-app"
    assert (directory / PINNED / APP).read_bytes() == b"old-app"


def test_a_launcher_whose_old_app_folder_is_gone_is_left_alone(prefix, tmp_path):
    # held: the updater deleted the old app folder; the new one is what runs, so Play must
    # neither fail nor unpack the pinned launcher again.
    directory = spl.launcher_dir(prefix)
    (directory / NEWER).mkdir(parents=True)
    (directory / NEWER / APP).write_bytes(b"new-app")
    (directory / "Launcher.exe").write_bytes(b"stub")
    exe, downloads = _ensure(prefix, tmp_path, download=lambda *a: pytest.fail("downloaded"))
    assert downloads == [] and exe.is_file()
    assert (directory / NEWER / APP).read_bytes() == b"new-app"


def test_a_launcher_stub_with_no_program_behind_it_is_repaired(prefix, tmp_path):
    """``Launcher.exe`` with no app folder is a launcher that starts nothing.

    A self-update that deleted the old app folder and died before writing the new one (or
    a user who deleted the versioned folder) leaves exactly this. ``ensure_launcher`` only
    asks whether ``Launcher.exe`` is a plain file, so every later Play hands Wine a stub
    that cannot find its program and Nadare never says anything: the game just does not
    start.
    """
    directory = spl.launcher_dir(prefix)
    directory.mkdir(parents=True)
    (directory / "Launcher.exe").write_bytes(b"stub")
    exe, downloads = _ensure(prefix, tmp_path)
    assert downloads, "a Launcher.exe with no app folder was trusted as a complete launcher"
    assert any(path.is_file() and not path.is_symlink() for path in exe.parent.glob(f"*/{APP}")), (
        "the launcher Nadare hands to Wine has no program folder"
    )


# ------------------------- 6. the user uninstalls the launcher from inside Wine
def test_the_binding_is_written_before_the_launcher_starts(backend, monkeypatch, prefix):
    # held: the launcher must never start without its binding, or it shows the Download
    # button for a game Nadare already has. Play writes it first, then unpacks/starts.
    seen: dict[str, object] = {}

    def ensure(pfx, **_kw):
        seen["entries"] = _entries(spl.binding_path(pfx))
        exe = spl.launcher_path(pfx)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    assert seen["entries"] == [
        {"SilverPalacerPath": sp.windows_path(prefix, backend.install_dir()), "version": 1}
    ]


def test_play_recreates_a_binding_folder_the_user_deleted(backend, monkeypatch, prefix):
    # held: the user deleted the launcher's AppData folder (or only the binding); Play
    # makes it again, with a digest the launcher accepts.
    _fake_launcher(monkeypatch, prefix)
    assert not spl.binding_path(prefix).parent.exists()
    backend._write_version_file("1.0.0.0", "silverpalace")
    backend._direct_argv(backend.direct_target())
    assert _entries(spl.binding_path(prefix))[0]["SilverPalacerPath"] == sp.windows_path(
        prefix, backend.install_dir()
    )


def test_play_after_the_launcher_was_uninstalled_unpacks_it_again(prefix, tmp_path):
    # held: the user ran the launcher's own uninstaller (its folder is gone) but the
    # binding it wrote is still there; the next Play unpacks the launcher again and the
    # binding still names Nadare's game folder.
    game = tmp_path / "game"
    game.mkdir()
    spl.write_binding(prefix, game)
    before = spl.binding_path(prefix).read_bytes()
    exe, downloads = _ensure(prefix, tmp_path)
    assert downloads and exe.is_file()
    assert spl.write_binding(prefix, game) is False
    assert spl.binding_path(prefix).read_bytes() == before


# ----------------------------------- 7. the launcher stays open, patching, after exit
def _watch(backend, monkeypatch, steps, launcher_scan=None):
    """Run ``_watch_game_process`` over scripted polls: ``[(clock_jump, game_pids), ...]``.

    ``launcher_scan`` answers a query that names the launcher's processes (an updater that
    is patching).
    """
    from nadare.backends.winegame_parts import launching

    stopped: list[bool] = []
    monkeypatch.setattr(backend, "stop", lambda: stopped.append(True))
    monkeypatch.setattr(backend, "info", lambda *args, **kwargs: None)
    backend.ctx.emit = lambda event: None
    polls = iter([pids for _jump, pids in steps])
    launcher = {name.lower() for name in type(backend).launcher_process_names}

    def scan(query):
        names = {str(name).lower() for name in (query.names or ())}
        if launcher_scan is not None and names & launcher:
            return launcher_scan()
        return next(polls, [])

    monkeypatch.setattr(launching, "scan_pids", scan)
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
    return stopped, closed


def test_the_watcher_does_not_close_the_launcher_while_its_updater_patches(backend, monkeypatch):
    """Closing the launcher here kills ``Update.exe`` in the middle of a patch.

    The user closed the game, the launcher window stayed open (as it does), and the user
    pressed Download/Repair in it: ``Update.exe`` is now replacing game files. The watcher
    only counts the game's processes, so after 30 s it calls ``stop()``, which ends in
    ``wineserver -k`` for the whole prefix and takes the patcher down mid-patch. At best
    the launcher has to start over; if its patch is not atomic the game folder is left
    half-updated (and a version the launcher already wrote can make Nadare say it is
    up to date).
    """
    steps = [(1.0, [7])] + [(1.0, [])] * 90
    stopped, _closed = _watch(backend, monkeypatch, steps, launcher_scan=lambda: [4242])
    assert stopped == [], "the launcher's updater was killed mid-patch by the exit watcher"


def test_a_game_restarted_from_the_launcher_inside_the_grace_keeps_it_open(backend, monkeypatch):
    # held: the user closes the game, then starts it again from the launcher 20 s later.
    # The grace restarts, so the launcher is not closed under the second run.
    grace = int(backend.game_closed_grace_seconds)
    steps = [(1.0, [7])] + [(1.0, [])] * 20 + [(1.0, [8])] * 5 + [(1.0, [])] * (grace - 1)
    stopped, _closed = _watch(backend, monkeypatch, steps)
    assert stopped == []


def test_update_is_refused_when_only_the_launchers_updater_runs(backend, monkeypatch):
    # held: the launcher is minimized to the tray and only Update.exe is alive; it still
    # patches the game folder, so Update/Repair must wait for it.
    from nadare.backends import winegame
    from nadare.backends.launcher_guard import PublisherLauncherGuard

    def scan(query):
        names = {str(name).lower() for name in (query.names or ())}
        return [4242] if "update.exe" in names else []

    monkeypatch.setattr(winegame, "scan_pids", scan)
    # The fixture blanks the guard (no Wine on this host); this test is about it.
    monkeypatch.setattr(
        type(backend), "_launcher_running", PublisherLauncherGuard._launcher_running
    )
    with pytest.raises(BackendError, match="Close the Silver Palace launcher"):
        backend._refuse_if_running("updating it")


# --------------------------------------- 8. Nadare's buttons while the launcher runs
def test_uninstall_is_refused_while_only_the_launcher_is_open(backend, monkeypatch):
    """Uninstall deletes the prefix the open launcher runs from and patches.

    ``status()`` only scans the game's processes, so a launcher the user opened from its
    own desktop shortcut (or left open after the game) does not make the game "running",
    and ``removal._running_problem`` lets the delete through. The launcher is then killed
    with its files removed under it, mid-download or mid-patch; the same function already
    refuses for an unknown prefix that holds any Wine process, so the two paths disagree.
    """
    from nadare.backends import winegame
    from nadare.backends.launcher_guard import PublisherLauncherGuard
    from nadare.core import removal

    launcher = {name.lower() for name in type(backend).launcher_process_names}

    def scan(query):
        names = {str(name).lower() for name in (query.names or ())}
        return [4242] if names & launcher else []

    monkeypatch.setattr(winegame, "scan_pids", scan)
    # The fixture blanks the guard (no Wine on this host); this test is about it.
    monkeypatch.setattr(
        type(backend), "_launcher_running", PublisherLauncherGuard._launcher_running
    )
    assert backend._launcher_running() is True  # Nadare can see the launcher
    problem = removal._running_problem_for(backend)
    assert problem is not None, "Uninstall would delete the prefix under the open launcher"
