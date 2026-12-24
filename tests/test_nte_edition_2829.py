# SPDX-License-Identifier: GPL-3.0-or-later
"""#2829: choosing NTE's UHD or HD edition in Nadare.

UHD stays at the top of the game folder, HD goes into ``hd/`` with its own marker and version
record. Until a newly chosen edition is completely there the game keeps starting with the one
that is; nothing of the old edition is deleted unless the player says so.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import dataclasses

import pytest
from _backend_helpers import make_context
from _httpserver import Server
from test_nte_16_tags_2580 import V16, content

from nadare.backends import nte_edition
from nadare.backends.direct import NteDirectBackend
from nadare.backends.nte_updates import LAUNCHER_SETTINGS, own_folder
from nadare.core import directdl, diskspace
from nadare.core.backends import REMOVE_OLD_FIRST, BackendError
from nadare.core.sources import nte

ROOT = "https://ntecdn1.perfectworld.com/clientRes/PC_160"
HD_EXE = "hd/" + nte.EXE
REAL_CHECK_SPACE = diskspace.check_space
VERSIONS = {"uhd": "1.6.4", "hd": "1.6.3"}


@pytest.fixture
def game(tmp_path, monkeypatch):
    """``game(edition)`` is a backend whose downloads come from a local server."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(diskspace, "check_space", lambda *a, **k: None)
    servers = []

    def factory(_fetch=None, *, edition="uhd", tags="none", version=None, **_kw):
        plan = nte.plan_from_xml(
            V16, ROOT, version or VERSIONS[edition], tags=tags, edition=edition
        )
        server = Server({f"/{f.md5}": content(f.path) for f in plan.files})
        servers.append(server)
        files = tuple(dataclasses.replace(f, url=f"{server.url}/{f.md5}") for f in plan.files)
        return dataclasses.replace(plan, files=files)

    monkeypatch.setattr(NteDirectBackend, "plan_factory", staticmethod(factory))

    def build(edition=None, **values):
        values = {
            "install_dir": str(tmp_path / "nte"),
            "prefix": str(tmp_path / "prefix"),
            "nte_voice_packs": "all",
            **values,
        }
        if edition is not None:
            values["nte_edition"] = edition
        (tmp_path / "prefix" / "drive_c").mkdir(parents=True, exist_ok=True)
        backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
        monkeypatch.setattr(backend, "_launcher_running", lambda: False)
        monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
        monkeypatch.setattr(backend, "_ensure_direct_prefix", lambda: None)
        monkeypatch.setattr(backend, "_ensure_default_runner", lambda strict=False: None)
        return backend

    build.root = tmp_path / "nte"
    yield build
    for server in servers:
        server.close()


def _files(root):
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and p.parts[len(root.parts)] in ("Client", "hd")
    }


def test_the_default_is_uhd_in_the_folder_it_always_had(game):
    backend = game()
    backend.install()
    assert (game.root / nte.EXE).is_file() and not (game.root / "hd").exists()
    assert "edition" not in backend.plan_kwargs()
    assert backend.status().version == "1.6.4"


def test_a_fresh_hd_install(game):
    backend = game("hd")
    backend.install()
    status = game("hd").status()
    assert not (game.root / "Client").exists()
    assert game("hd").direct_target() == game.root / HD_EXE
    assert (status.state, status.version) == ("installed", "1.6.3")
    assert not status.data.get("update_available")
    assert status.data["can_repair"] is True
    assert own_folder(game.root) is None, "Nadare's hd folder is not the launcher's"
    game("hd").repair()
    assert game("hd").verify()


def test_choosing_hd_is_offered_as_an_update_and_uhd_keeps_playing(game):
    game().install()
    backend = game("hd")
    status = backend.status()
    assert (status.state, status.version) == ("installed", "1.6.4")
    assert status.data["update_available"] and status.data["pending_quality"] == "hd"
    assert "HD" in status.data["latest_version"]
    assert backend.direct_target() == game.root / nte.EXE


def test_the_switch_downloads_hd_beside_uhd_though_its_version_is_lower(game):
    game().install()
    before = _files(game.root)
    game("hd").update()
    assert before < _files(game.root)
    status = game("hd").status()
    assert (status.version, bool(status.data.get("update_available"))) == ("1.6.3", False)
    # And back: UHD is still there, nothing to download.
    back = game("uhd").status()
    assert (back.version, bool(back.data.get("update_available"))) == ("1.6.4", False)


def test_a_stopped_switch_leaves_the_old_edition_playable(game, monkeypatch):
    game().install()
    backend = game("hd")
    real = nte_edition.directdl.sync

    def stopped(plan, dest, **kw):
        kw["changed"].set() if "changed" in kw else None
        (dest / "hd" / "Client").mkdir(parents=True, exist_ok=True)
        raise nte_edition.directdl.DirectError("network gone")

    monkeypatch.setattr(nte_edition.directdl, "sync", stopped)
    with pytest.raises(BackendError):
        backend.update()
    status = game("hd").status()
    assert (status.state, status.version) == ("installed", "1.6.4")
    assert status.data["pending_quality"] == "hd"
    assert game("hd").direct_target() == game.root / nte.EXE
    assert game("uhd").status().data.get("update_available") is False

    monkeypatch.setattr(nte_edition.directdl, "sync", real)
    game("hd").update()
    assert game("hd").direct_target() == game.root / HD_EXE


def test_a_switch_that_cannot_fit_is_refused_before_anything_is_written(game, monkeypatch):
    game().install()

    def full(path, need, *a, **k):
        assert need == sum(f.size for f in nte.plan_from_xml(V16, ROOT, "1.6.3", tags="all").files)
        raise BackendError("not enough free space")

    monkeypatch.setattr(diskspace, "check_space", full)
    with pytest.raises(BackendError, match="not enough") as refused:
        game("hd").update()
    # Both editions are there until the switch is done, so say why and what helps.
    assert "UHD stays until HD is complete" in refused.value.message
    assert "uninstall the game and install HD" in refused.value.message
    assert not (game.root / "hd").exists()


def test_a_uhd_update_is_not_offered_or_blocked_by_the_hd_version(game):
    game().install()
    game("hd").update()
    game("hd")._write_latest("1.6.9")
    assert game("hd").status().data["update_available"] is True
    assert game("uhd").status().data["update_available"] is False


def _record(root, folder, version):
    path = root / "NTEGlobal/UserData/Patcher" / folder / "PatcherSDK/config.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"<config><ResVersion>{version}</ResVersion></config>")
    (path.parent / "ResList.xml").write_text("<ResList/>")
    return path.parent


def test_only_the_changed_editions_launcher_records_are_moved(game):
    game().install()
    uhd, hd = _record(game.root, "", "1.6.4"), _record(game.root, "hd", "1.6.0")
    game("hd").update()
    assert uhd.is_dir() and not hd.exists()
    assert list(hd.parent.glob("PatcherSDK.nadare-*"))


def test_the_uhd_record_does_not_count_for_hd(game):
    game("hd").install()
    _record(game.root, "", "1.5.12")
    assert game("hd")._retire_stale_launcher_record() is None
    stale = _record(game.root, "hd", "1.6.0")
    assert game("hd")._retire_stale_launcher_record() is not None
    assert not stale.exists()


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (None, b"[MulClient]\r\nCategory=hd\r\n"),
        (b"[GENERAL]\nMain=1\n", b"[GENERAL]\nMain=1\n[MulClient]\nCategory=hd\n"),
        (b"[MulClient]\r\nCategory=fhd\r\nX=1\r\n", b"[MulClient]\r\nCategory=hd\r\nX=1\r\n"),
        (
            b"[MulClient]\nX=1\n[A]\nCategory=q\n",
            b"[MulClient]\nCategory=hd\nX=1\n[A]\nCategory=q\n",
        ),
        (b"[A]\nB=\xff\xfe", b"[A]\nB=\xff\xfe\n[MulClient]\nCategory=hd\n"),
    ],
)
def test_play_tells_the_launcher_which_edition(game, text, want):
    game("hd").install()
    path = game.root / LAUNCHER_SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        path.write_bytes(text)
    game("hd")._pick_in_launcher()
    assert path.read_bytes() == want


def test_a_uhd_only_install_leaves_the_launchers_settings_alone(game):
    game().install()
    path = game.root / LAUNCHER_SETTINGS
    path.parent.mkdir(parents=True)
    path.write_bytes(b"[MulClient]\nCategory=hd\n")
    game()._pick_in_launcher()
    assert path.read_bytes() == b"[MulClient]\nCategory=hd\n"


def test_the_old_edition_is_offered_for_removal_only_when_the_new_one_is_complete(game):
    game().install()
    assert game("hd").other_quality_folders() == []
    game("hd").update()
    assert [(q, p) for q, p, _s in game("hd").other_quality_folders()] == [
        ("uhd", game.root / "Client")
    ]
    assert [(q, p) for q, p, _s in game("uhd").other_quality_folders()] == [
        ("hd", game.root / "hd")
    ]


@pytest.mark.parametrize(("keep", "gone"), [("hd", "uhd"), ("uhd", "hd")])
def test_removing_the_old_edition_keeps_the_other_and_it_can_come_back(game, keep, gone):
    game().install()
    game("hd").update()
    records = _record(game.root, "" if gone == "uhd" else "hd", "1.6.3")
    freed, warnings = game(keep).remove_other_qualities(only=[gone])
    assert freed > 0 and not warnings
    assert not records.exists(), "the launcher must not trust a list of removed files"
    status = game(keep).status()
    assert (status.state, status.version) == ("installed", VERSIONS[keep])
    assert game(keep).other_quality_folders() == []
    assert game(gone).status().data["pending_quality"] == gone
    game(gone).update()
    assert game(gone).status().version == VERSIONS[gone]


def test_a_launcher_made_hd_folder_is_not_offered_for_removal(game):
    game().install()
    made = game.root / HD_EXE
    made.parent.mkdir(parents=True)
    made.write_bytes(b"MZ")
    assert game("uhd").other_quality_folders() == []


def test_an_hd_install_added_again_without_settings_stays_hd(game):
    game("hd").install()
    status = game().status()
    assert (status.version, bool(status.data.get("update_available"))) == ("1.6.3", False)


def test_in_launcher_mode_the_switch_is_left_to_the_launcher(game):
    game().install()
    backend = game("hd", nte_updates="launcher")
    assert not backend.status().data.get("update_available")
    with pytest.raises(BackendError, match="launcher"):
        backend.update()


def test_a_linked_hd_folder_is_refused(game, tmp_path):
    game().install()
    (tmp_path / "elsewhere").mkdir()
    (game.root / "hd").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(BackendError, match="link"):
        game("hd").update()
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_the_install_dialog_asks_for_the_edition_with_its_size():
    assert NteDirectBackend.install_choice == nte_edition.OPTION_KEY
    sizes = NteDirectBackend.install_choice_sizes
    assert set(sizes) == {"uhd", "hd"} and sizes["hd"] < sizes["uhd"]
    assert NteDirectBackend.install_size_hint == sizes["uhd"]


def test_removing_hd_puts_the_launcher_back_on_uhd(game):
    game().install()
    game("hd").update()
    game("hd")._pick_in_launcher()
    path = game.root / LAUNCHER_SETTINGS
    assert b"Category=hd" in path.read_bytes()
    game("uhd").remove_other_qualities(only=["hd"])
    assert b"Category=fhd" in path.read_bytes()


def test_the_scan_takes_the_whole_game_before_the_launcher_was_ever_opened(game):
    from types import SimpleNamespace

    from nadare.core import librarywalk

    game("hd").install()
    spec = SimpleNamespace(kind="direct-nte", title="NTE")
    assert librarywalk._guess(spec, game.root / "hd", None, []).install_dir == game.root


@pytest.fixture
def settings(game, tmp_path, monkeypatch):
    """``settings(saved, pick)`` saves the Settings page and returns (profile, asked, requested)."""
    from PyQt6.QtCore import QThreadPool
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from nadare.core.config import Config
    from nadare.gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    asked, requested = [], []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes,
    )
    for kind in ("warning", "information", "critical", "open"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: None)

    def save(saved, pick, **values):
        config = Config.load(tmp_path / "settings.json")
        if saved:
            values["nte_edition"] = saved
        config.add_profile(
            "n",
            backend="direct-nte",
            title="N",
            install_dir=str(game.root),
            prefix=str(tmp_path / "prefix"),
            **values,
        )
        config.save()
        page = SettingsPage()
        page.download_requested.connect(requested.append)
        try:
            page.load(config, "n")
            QThreadPool.globalInstance().waitForDone(5000)
            app.processEvents()
            combo = page._option_widgets["nte_edition"]
            shown = combo.currentData()
            combo.setCurrentIndex(combo.findData(pick))
            page.save()
        finally:
            page.deleteLater()
            app.processEvents()
        return shown, config.profiles["n"].get("nte_edition"), asked, requested

    return save


def test_settings_asks_to_download_the_other_edition(game, settings):
    game().install()
    shown, stored, asked, requested = settings(None, "hd")
    assert (shown, stored, requested) == ("uhd", "hd", ["n"])
    assert len(asked) == 1 and "HD files" in asked[0]


def test_settings_keeps_uhd_when_only_hd_is_installed(game, settings):
    game("hd").install()
    shown, stored, _asked, requested = settings(None, "uhd")
    assert (shown, stored, requested) == ("hd", "uhd", ["n"])


def test_settings_asks_nothing_for_an_edition_that_is_there(game, settings):
    game().install()
    game("hd").update()
    assert settings("hd", "uhd")[1:] == ("uhd", [], [])


def test_settings_asks_nothing_when_the_launcher_updates_the_game(game, settings):
    game().install()
    assert settings(None, "hd", nte_updates="launcher")[2:] == ([], [])


def test_the_page_says_to_accept_the_launchers_own_update():
    """#2829: a launcher older than the editions looks only for UHD and offers it whole."""
    notice = NteDirectBackend.page_notice[0]
    assert "press Update" in notice and "HD needs it" in notice


def _big_update(game, monkeypatch, free):
    """An installed game whose next version replaces a file, on a disk with ``free`` bytes."""
    game().install()
    monkeypatch.setitem(VERSIONS, "uhd", "1.6.5")
    (game.root / nte.EXE).write_bytes(b"")
    monkeypatch.setattr(diskspace, "check_space", REAL_CHECK_SPACE)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: free)
    _record(game.root, "", "1.6.4")


def test_an_update_that_cannot_fit_leaves_the_game_as_it_was(game, monkeypatch):
    _big_update(game, monkeypatch, 0)
    before = _files(game.root)
    with pytest.raises(BackendError, match="Not enough disk space") as refused:
        game().update()
    assert "old and new files are both there" in refused.value.message
    assert "Nothing was changed" in refused.value.message
    assert refused.value.code == 4
    # No records moved aside, no unfinished-install marker: the old version still plays.
    assert _files(game.root) == before


def test_reinstalling_is_only_suggested_when_it_would_fit(game, monkeypatch):
    _big_update(game, monkeypatch, 0)
    monkeypatch.setattr(diskspace, "tree_bytes", lambda _path: 10**9)
    with pytest.raises(BackendError) as refused:
        game().update()
    assert "uninstall the game and install it again" in refused.value.message
    monkeypatch.setattr(diskspace, "tree_bytes", lambda _path: 0)
    with pytest.raises(BackendError) as refused:
        game().update()
    assert "install it again" not in refused.value.message


# ---- removing the old files first, when both versions do not fit ------------


def _tight_disk(game, monkeypatch, room):
    """An installed 1.6.4 and a 1.6.5 replacing its program, on a disk of ``room`` spare bytes.

    Free space follows what is on the disk, as it does for a player.
    """
    game().install()
    monkeypatch.setitem(VERSIONS, "uhd", "1.6.5")
    exe = game.root / nte.EXE
    exe.write_bytes(b"o" * 50_000_000)
    _record(game.root, "", "1.6.4")
    total = diskspace.tree_bytes(game.root) + room
    monkeypatch.setattr(diskspace, "check_space", REAL_CHECK_SPACE)
    monkeypatch.setattr(
        diskspace, "free_bytes", lambda _path: max(0, total - diskspace.tree_bytes(game.root))
    )
    return exe


def _sign_in(root, prefix):
    kept = [
        root / LAUNCHER_SETTINGS,
        root / "NTEGlobal/UserData/cef_cache_0/Cookies",
        root / "my notes.txt",
        prefix / "drive_c/users/steamuser/AppData/Local/HT/Saved_Global/SaveGames/a.sav",
    ]
    for path in kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep " + path.name.encode())
    return {path: path.read_bytes() for path in kept}


def test_a_full_disk_offers_to_remove_the_old_files_first(game, monkeypatch):
    exe = _tight_disk(game, monkeypatch, 0)
    before = _files(game.root)
    with pytest.raises(BackendError) as refused:
        game().update()
    assert REMOVE_OLD_FIRST in refused.value.message
    assert "Nothing was changed" in refused.value.message
    assert _files(game.root) == before and exe.stat().st_size == 50_000_000


def test_removing_the_old_files_first_updates_and_keeps_the_sign_in(game, monkeypatch, tmp_path):
    exe = _tight_disk(game, monkeypatch, 0)
    kept = _sign_in(game.root, tmp_path / "prefix")
    backend = game()
    with backend.removing_old_files():
        backend.update()
    assert exe.read_bytes() == content(nte.EXE)
    assert {path: path.read_bytes() for path in kept} == kept
    status = game().status()
    assert status.state == "installed" and status.version == "1.6.5"


def test_the_old_files_stay_when_both_versions_fit(game, monkeypatch):
    exe = _tight_disk(game, monkeypatch, 10**9)
    seen = []
    real = directdl.sync
    monkeypatch.setattr(
        directdl, "sync", lambda *a, **k: seen.append(exe.exists()) or real(*a, **k)
    )
    backend = game()
    with backend.removing_old_files():
        backend.update()
    assert seen == [True]


def test_nothing_is_removed_when_the_new_version_would_still_not_fit(game, monkeypatch):
    _tight_disk(game, monkeypatch, 0)
    (game.root / nte.EXE).write_bytes(b"")
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 0)
    before = _files(game.root)
    backend = game()
    with backend.removing_old_files(), pytest.raises(BackendError) as refused:
        backend.update()
    assert REMOVE_OLD_FIRST not in refused.value.message
    assert _files(game.root) == before


@pytest.fixture
def old_files(game, monkeypatch):
    """The names ``_old_files`` picks for a new list and a record of the old version."""
    root = game.root
    for name, data in {
        nte.EXE: b"old game",
        "Client/dropped.pak": b"dropped",
        "Client/changed.pak": b"changed by the player",
        "NTEGlobal/UserData/account.dat": b"sign-in",
        "nteglobal/launcher.dll": b"launcher",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def pick(new=(), dropped=None):
        monkeypatch.setattr(
            directdl,
            "_dropped_loose_files",
            lambda *_a, **_k: {name: {"size": size} for name, size in (dropped or {}).items()},
        )
        files = [directdl.RemoteFile(name, "http://127.0.0.1/none", 1) for name in new]
        plan = directdl.Plan("nte", "1.6.5", files=tuple(files), exe=nte.EXE)
        old, _freed = game()._old_files(plan, files, root)
        return sorted(path.relative_to(root).as_posix() for path in old)

    return pick


def test_the_launchers_folder_is_never_an_old_file(old_files):
    """Its sign-in lives there: not even a list or a record that names it may remove it."""
    account, library = "NTEGlobal/UserData/account.dat", "nteglobal/launcher.dll"
    assert old_files(new=(nte.EXE, account, library)) == [nte.EXE]
    assert old_files(dropped={"Client/dropped.pak": 7, account: 7, library: 8}) == [
        "Client/dropped.pak"
    ]


def test_a_dropped_file_that_was_changed_is_not_an_old_file(old_files):
    dropped = {"Client/dropped.pak": 7, "Client/changed.pak": 7}
    assert old_files(dropped=dropped) == ["Client/dropped.pak"]


def test_a_file_with_a_second_name_frees_nothing(game, monkeypatch):
    exe = _tight_disk(game, monkeypatch, 0)
    os.link(exe, game.root.parent / "copy")
    backend = game()
    with backend.removing_old_files(), pytest.raises(BackendError, match="Not enough"):
        backend.update()
    assert exe.stat().st_size == 50_000_000


def test_a_download_that_stops_after_the_removal_is_resumed(game, monkeypatch, tmp_path):
    exe = _tight_disk(game, monkeypatch, 0)
    kept = _sign_in(game.root, tmp_path / "prefix")
    real = directdl.sync

    def offline(*_args, **_kwargs):
        raise directdl.DirectError("the connection was lost")

    monkeypatch.setattr(directdl, "sync", offline)
    backend = game()
    with backend.removing_old_files(), pytest.raises(BackendError, match="connection was lost"):
        backend.update()
    assert not exe.exists()
    # The old version is gone: the page must offer RESUME, never Play.
    assert game()._install_marker_path().exists()
    assert game().status().state != "installed"
    monkeypatch.setattr(directdl, "sync", real)
    game().install()
    assert exe.read_bytes() == content(nte.EXE)
    assert game().status().state == "installed"
    assert {path: path.read_bytes() for path in kept} == kept


def test_retry_goes_on_after_the_old_files_are_gone(game, monkeypatch, tmp_path):
    """The failure box's Retry runs update again, and the game's exe was removed with the rest."""
    exe = _tight_disk(game, monkeypatch, 0)
    real = directdl.sync

    def offline(*_args, **_kwargs):
        raise directdl.DirectError("the connection was lost")

    monkeypatch.setattr(directdl, "sync", offline)
    backend = game()
    with backend.removing_old_files(), pytest.raises(BackendError, match="connection was lost"):
        backend.update()
    assert not exe.exists()
    monkeypatch.setattr(directdl, "sync", real)
    game().update()
    assert exe.read_bytes() == content(nte.EXE)
    assert game().status().state == "installed"


def test_a_repair_never_offers_to_remove_the_old_files(game, monkeypatch):
    _tight_disk(game, monkeypatch, 0)
    with pytest.raises(BackendError) as refused:
        game().repair()
    assert REMOVE_OLD_FIRST not in refused.value.message
