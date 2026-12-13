# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace starts through the publisher's launcher (#1979).

The game only runs when its launcher starts it, so Play unpacks the launcher from the
publisher's installer (pinned by the index) into the prefix, tells it where Nadare's game
folder is through the launcher's binding file, and opens it on its Start Game button. The
launcher may update the game itself; Nadare then records that version instead of taking the
files back to an older list.
"""

from __future__ import annotations

import hashlib
import json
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


def _fields(text: str):
    line, digest = text.split("\n")
    assert hashlib.sha256(line.encode("utf-8")).hexdigest() == digest
    return json.loads(line)


# ---------------------------------------------------------------- the binding file
def test_the_binding_names_the_game_folder_with_its_sha256(prefix, tmp_path):
    game = tmp_path / "games" / "Silver Palace"
    assert spl.write_binding(prefix, game) is True
    path = spl.binding_path(prefix)
    assert path.parts[-4:] == (
        "AppData",
        "Roaming",
        "SilverPalaceLauncherGlobal",
        "game_install_binding.conf.dat",
    )
    assert _fields(path.read_text(encoding="utf-8")) == [
        {"SilverPalacerPath": sp.windows_path(prefix, game), "version": 1}
    ]


def test_the_binding_replaces_one_for_another_folder(prefix, tmp_path):
    spl.write_binding(prefix, tmp_path / "old")
    spl.write_binding(prefix, tmp_path / "new")
    entries = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))
    assert entries == [
        {"SilverPalacerPath": sp.windows_path(prefix, tmp_path / "new"), "version": 1}
    ]


def test_the_same_binding_is_not_rewritten(prefix, tmp_path):
    spl.write_binding(prefix, tmp_path / "g")
    assert spl.write_binding(prefix, tmp_path / "g") is False


def test_a_binding_the_launcher_wrote_with_slashes_counts_as_the_same(prefix, tmp_path):
    game = tmp_path / "g"
    entry = [{"SilverPalacerPath": sp.windows_path(prefix, game).replace("\\", "/"), "version": 1}]
    line = json.dumps(entry, separators=(",", ":"))
    path = spl.binding_path(prefix)
    path.parent.mkdir(parents=True)
    path.write_text(line + "\n" + hashlib.sha256(line.encode()).hexdigest(), encoding="utf-8")
    assert spl.write_binding(prefix, game) is False


def test_the_binding_is_not_written_through_a_linked_folder(prefix, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    roaming = spl.binding_path(prefix).parent.parent
    roaming.parent.mkdir(parents=True)
    roaming.symlink_to(outside, target_is_directory=True)
    with pytest.raises(spl.SilverPalaceLauncherError):
        spl.write_binding(prefix, tmp_path / "g")
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------- unpacking the launcher
def _payload(out: Path) -> None:
    (out / "1.2.8.2345").mkdir(parents=True)
    (out / "1.2.8.2345" / "SilverPalaceLauncherGlobal.exe").write_bytes(b"app")
    (out / "Launcher.exe").write_bytes(b"stub")
    (out / "Uninstaller.exe").write_bytes(b"uninstall")


def _fake_7z(payload=_payload):
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        out = Path(next(a for a in argv if a.startswith("-o"))[2:])
        payload(out)

        class R:
            returncode = 0
            stderr = ""

        return R()

    return run, calls


CDN_EXE = "https://p7m2vn8h.elementagames.com/lch/9fd4/abc/SilverPalace_1.2.9_2400.exe"


def _ensure(prefix, tmp_path, **kw):
    downloads = []

    def download(url, dest):
        downloads.append(url)
        Path(dest).write_bytes(b"installer")

    kw.setdefault("download", download)
    kw.setdefault("which", lambda name: "/usr/bin/7z")
    kw.setdefault("pin_check", lambda path: None)
    kw.setdefault("pin_require", lambda url: None)
    kw.setdefault("resolve_url", lambda: CDN_EXE)
    run, calls = _fake_7z(kw.pop("payload", _payload))
    kw.setdefault("run", run)
    exe = spl.ensure_launcher(prefix, data_dir=tmp_path / "data", **kw)
    return exe, downloads, calls


def test_an_unpacked_launcher_is_used_as_it_is(prefix, tmp_path):
    exe = spl.launcher_path(prefix)
    app = exe.parent / "1.2.9.0" / spl.LAUNCHER_APP
    app.parent.mkdir(parents=True)
    exe.write_bytes(b"stub")
    app.write_bytes(b"app")
    got, downloads, calls = _ensure(prefix, tmp_path)
    assert got == exe and downloads == [] and calls == []


def test_the_launcher_is_unpacked_from_the_installer_into_program_files(prefix, tmp_path):
    exe, downloads, calls = _ensure(prefix, tmp_path)
    assert (
        exe == prefix / "drive_c" / "Program Files" / "SilverPalaceLauncherGlobal" / "Launcher.exe"
    )
    assert exe.read_bytes() == b"stub"
    assert not (tmp_path / "data/silverpalace").exists()
    assert (exe.parent / "1.2.8.2345" / "SilverPalaceLauncherGlobal.exe").is_file()
    # The uninstaller has no use in a prefix Nadare manages.
    assert not (exe.parent / "Uninstaller.exe").exists()
    assert downloads == [CDN_EXE] and calls[0][:2] == ["/usr/bin/7z", "x"]


def test_no_pin_no_download(prefix, tmp_path):
    def refuse(url):
        raise BackendError("no checksum")

    with pytest.raises(BackendError, match="checksum"):
        _ensure(prefix, tmp_path, pin_require=refuse)
    assert not spl.launcher_path(prefix).exists()


def test_an_installer_that_does_not_match_its_pin_is_dropped(prefix, tmp_path):
    def mismatch(path):
        raise spl.SilverPalaceLauncherError("checksum mismatch")

    with pytest.raises(spl.SilverPalaceLauncherError, match="mismatch"):
        _ensure(prefix, tmp_path, pin_check=mismatch)
    assert not spl.launcher_path(prefix).exists()
    assert not any((tmp_path / "data").rglob("*.exe"))


def test_an_installer_without_the_launcher_installs_nothing(prefix, tmp_path):
    def empty(out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        (out / "readme.txt").write_text("x")

    with pytest.raises(spl.SilverPalaceLauncherError, match="Launcher.exe"):
        _ensure(prefix, tmp_path, payload=empty)
    assert not spl.launcher_dir(prefix).exists()


def test_no_7zip_says_what_to_install(prefix, tmp_path):
    with pytest.raises(spl.SilverPalaceLauncherError, match="7-Zip"):
        _ensure(prefix, tmp_path, which=lambda name: None)


def test_the_launcher_is_not_written_through_a_linked_program_files(prefix, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (prefix / "drive_c" / "Program Files").symlink_to(outside, target_is_directory=True)
    with pytest.raises(spl.SilverPalaceLauncherError):
        _ensure(prefix, tmp_path)
    assert list(outside.iterdir()) == []


def test_the_installer_is_pinned_by_the_index():
    from nadare.core import installerpins

    plan = installerpins.resolve(
        sp.INSTALLER_PIN_TAG, redirect=lambda url: CDN_EXE + "?", head=lambda url: 123
    )
    assert plan.archives[0].source.url == CDN_EXE


# ------------------------------------------------- the installer follows the site's link
def test_the_installer_is_where_the_sites_download_link_points():
    asked = []

    def redirect(url):
        asked.append(url)
        return CDN_EXE + "?"  # the site's redirect ends in an empty query

    assert sp.resolve_installer_url(redirect=redirect) == CDN_EXE
    assert asked == [sp.DOWNLOAD_LINK]
    assert sp.DOWNLOAD_LINK.startswith("https://hestore.elementagames.com/api/he/download?")


@pytest.mark.parametrize(
    "location",
    [
        None,
        "http://p7m2vn8h.elementagames.com/lch/SilverPalace.exe",
        "https://evil.example/SilverPalace.exe",
        "https://elementagames.com.evil.example/SilverPalace.exe",
        "https://p7m2vn8h.elementagames.com/lch/SilverPalace.zip",
    ],
)
def test_a_link_to_anything_but_a_publisher_exe_is_refused(location):
    with pytest.raises(sp.InstallerLinkError):
        sp.resolve_installer_url(redirect=lambda url: location)


def test_the_pin_must_name_the_exe_the_link_points_to(prefix, tmp_path):
    pinned = []
    exe, downloads, _ = _ensure(prefix, tmp_path, pin_require=pinned.append)
    assert pinned == [CDN_EXE] and downloads == [CDN_EXE]


def test_an_unreachable_download_link_downloads_nothing(prefix, tmp_path):
    def broken():
        raise sp.InstallerLinkError("no answer")

    with pytest.raises(spl.SilverPalaceLauncherError, match="no answer"):
        _ensure(prefix, tmp_path, resolve_url=broken, pin_require=pytest.fail)
    assert not spl.launcher_path(prefix).exists()


def test_the_installer_download_stays_on_publisher_hosts():
    assert sp.installer_host_allowed(CDN_EXE)
    assert not sp.installer_host_allowed("https://cdn.example/SilverPalace.exe")


# ---------------------------------------------------------------- the backend
@pytest.fixture
def backend(tmp_path, prefix):
    values = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    (b.install_dir() / "SilverPalaceClient.exe").write_bytes(b"exe")
    return b


def _fake_launcher(monkeypatch, prefix):
    exe = spl.launcher_path(prefix)

    def ensure(pfx, **_kw):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"stub")
        return exe

    monkeypatch.setattr(spl, "ensure_launcher", ensure)
    return exe


def test_play_opens_the_launcher_on_its_start_button(backend, monkeypatch, prefix):
    exe = _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace", {"launch_args": ["-X=1"]})
    argv = backend._direct_argv(backend.direct_target())
    assert argv == [str(exe), "--from-shortcut"]
    # The launcher finds the game through its binding and the game's version file.
    entries = _fields(spl.binding_path(prefix).read_text(encoding="utf-8"))
    assert entries[0]["SilverPalacerPath"] == sp.windows_path(prefix, backend.install_dir())
    assert sp.read_game_version(backend.install_dir()) == "1.0.0.0"


def test_play_leaves_a_newer_version_file_the_launcher_wrote(backend, monkeypatch, prefix):
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace")
    win = sp.windows_path(prefix, backend.install_dir())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_text(sp.game_conf_text("1.0.1.0", win, "2026-12-11"), encoding="utf-8")
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    backend._direct_argv(backend.direct_target())
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


def test_a_profile_program_starts_the_game_without_the_launcher(tmp_path, prefix, monkeypatch):
    values = {
        "prefix": str(prefix),
        "install_dir": str(tmp_path / "game"),
        "launch_exe": "SilverPalace/Binaries/Win64/SilverPalaceClient-Win64-Shipping.exe",
    }
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    monkeypatch.setattr(spl, "ensure_launcher", lambda *a, **k: pytest.fail("no launcher"))
    argv = b._direct_argv(b.direct_target())
    assert argv[0].endswith("SilverPalaceClient-Win64-Shipping.exe")


def test_play_never_writes_over_a_version_file_it_cannot_read(backend, monkeypatch, prefix):
    # A newer launcher may write it in a form Nadare does not know; an older version written
    # over it would make the launcher patch the game again.
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.0.0", "silverpalace")
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_bytes(b'{"GameVersion":"1.0.1.0","Salted":true}\nnot-a-plain-sha256')
    before = conf.read_bytes()
    backend._direct_argv(backend.direct_target())
    assert conf.read_bytes() == before


def test_play_writes_a_version_file_older_than_the_record(backend, monkeypatch, prefix):
    _fake_launcher(monkeypatch, prefix)
    backend._write_version_file("1.0.1.0", "silverpalace")
    win = sp.windows_path(prefix, backend.install_dir())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True)
    conf.write_text(sp.game_conf_text("1.0.0.0", win, "2026-12-11"), encoding="utf-8")
    backend._direct_argv(backend.direct_target())
    assert sp.read_game_version(backend.install_dir()) == "1.0.1.0"


def test_the_launcher_stays_open_while_the_game_restarts(backend, monkeypatch):
    from nadare.backends.winegame_parts import launching

    stopped = []
    monkeypatch.setattr(backend, "stop", lambda: stopped.append(True))
    monkeypatch.setattr(backend, "info", lambda text: None)
    backend.ctx.emit = lambda event: None
    # The game shows, goes away for 15 s (an in-game patch restarts it), then comes back.
    scans = iter([[1]] + [[]] * 15 + [[2]] * 5)
    monkeypatch.setattr(launching, "scan_pids", lambda query: next(scans))
    now = [0.0]
    monkeypatch.setattr(launching.time, "monotonic", lambda: now[0])

    class Done:
        def wait(self, interval):
            now[0] += 1
            return now[0] > 21

    import threading

    backend._watch_game_process(Done(), threading.Event())
    assert stopped == []
    assert type(backend).game_closed_grace_seconds >= 20


def test_no_file_check_while_the_launcher_is_open(backend, monkeypatch):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    for quick in (False, True):
        with pytest.raises(BackendError, match="Close the Silver Palace launcher"):
            backend.verify(quick=quick)


def test_play_and_stop_follow_the_game_not_the_launcher(backend):
    cls = type(backend)
    assert set(cls.game_process_names) == {
        "SilverPalaceClient.exe",
        "SilverPalaceClient-Win64-Shipping.exe",
    }
    assert "SilverPalaceLauncherGlobal.exe" in cls.launcher_process_names


def test_no_update_or_repair_while_the_launcher_is_open(backend, monkeypatch):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    with pytest.raises(BackendError, match="Close the Silver Palace launcher"):
        backend._refuse_if_running("updating it")


def _launcher_updated(backend, version="1.0.1.0"):
    win = sp.windows_path(backend.prefix(), backend.install_dir())
    conf = backend.install_dir().joinpath(*sp.GAME_CONF)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(sp.game_conf_text(version, win, "2026-12-11"), encoding="utf-8")


def test_a_version_the_launcher_installed_is_recorded(backend, monkeypatch):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    assert backend._adopt_launcher_version() == "1.0.1.0"
    assert backend._read_version_file()["version"] == "1.0.1.0"


@pytest.mark.parametrize("version", ["1.0.0.0", "0.9.0.0"])
def test_an_older_or_same_launcher_version_changes_nothing(backend, monkeypatch, version):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend, version)
    assert backend._adopt_launcher_version() is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


def test_nothing_is_recorded_while_the_launcher_may_still_be_patching(backend, monkeypatch):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: True)
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    assert backend._adopt_launcher_version() is None
    assert backend._read_version_file()["version"] == "1.0.0.0"


def test_an_update_the_launcher_already_applied_downloads_nothing(backend, monkeypatch):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    monkeypatch.setattr(type(backend), "_read_latest", lambda self: {"version": "1.0.1.0"})
    monkeypatch.setattr(type(backend), "_sync_direct", lambda self: pytest.fail("no sync"))
    backend.update()
    assert backend._read_version_file()["version"] == "1.0.1.0"


def test_an_older_list_never_takes_the_launchers_update_back(backend, monkeypatch, tmp_path):
    monkeypatch.setattr(type(backend), "_launcher_running", lambda self: False)
    backend._write_version_file("1.0.0.0", "silverpalace")
    _launcher_updated(backend)
    backend._adopt_launcher_version()
    with pytest.raises(BackendError, match="older than the installed 1.0.1.0"):
        backend._refuse_downgrade("1.0.0.0")


def test_a_sync_also_writes_the_binding(backend, prefix, tmp_path):
    raw = json.dumps(
        {
            "schema": 1,
            "game_tag": "silverpalace",
            "version": "1.0.0.0",
            "base_urls": ["https://sppkgprod.silverpalacegame.com/"],
            "files": [
                {
                    "path": "SilverPalaceClient.exe",
                    "size": 3,
                    "md5": hashlib.md5(b"exe").hexdigest(),
                    "url": "cli/x/SilverPalaceClient.exe",
                }
            ],
        }
    ).encode()
    idx = tmp_path / "idx"
    idx.mkdir()
    (idx / "sp.json").write_bytes(raw)
    (idx / "index.json").write_text(
        json.dumps(
            {
                "silverpalace": {
                    "version": "1.0.0.0",
                    "url": "sp.json",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            }
        )
    )
    backend._record_synced_version(sp.resolve(None, manifest_index=str(idx / "index.json")))
    assert spl.binding_path(prefix).is_file()


def test_a_sync_without_a_prefix_creates_none(tmp_path):
    values = {"prefix": str(tmp_path / "none"), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    b._write_binding()
    assert not (tmp_path / "none").exists()


def test_the_page_says_play_skips_the_launcher_and_that_it_can_be_turned_off(backend):
    text = " ".join(str(part) for part in type(backend).page_notice)
    assert "without the publisher's launcher" in text and "setting" in text


def test_the_page_notice_stays_short(backend):
    # The notice is shown in the install dialog and on the game page, above the buttons:
    # it says what matters to a player (size, the direct start, anti-cheat) and
    # leaves the rest to the docs (#1979).
    text = str(type(backend).page_notice[0])
    assert len(text) <= 240, len(text)
    assert text.count(". ") <= 2
    assert "GiB" in text and "launcher" in text and "anti-cheat" in text
