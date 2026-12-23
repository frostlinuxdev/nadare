# SPDX-License-Identifier: GPL-3.0-or-later
"""#2580: Perfect World's launcher and Nadare's record of the NTE install.

Play opens the launcher in either update mode. When Nadare updated the files past the version
the launcher recorded, all of the launcher's records are moved aside, so the launcher checks every
file. A file list left behind makes it delete each file that differs from that list.

A launcher that installed the game from nothing keeps it in its own folder (``fhd/Client``, record
under ``Patcher/fhd``); Nadare finds it there and leaves repairing it to the launcher.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.backends import nte_voices
from nadare.backends.direct import DirectBackend, NteDirectBackend
from nadare.core import directdl, nte_launcher
from nadare.core.backends import BackendError
from nadare.core.sources import nte

PATCHER = "NTEGlobal/UserData/Patcher/PatcherSDK/config.xml"
FHD_PATCHER = "NTEGlobal/UserData/Patcher/fhd/PatcherSDK/config.xml"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def _backend(tmp_path, updates: str | None = None):
    values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
    if updates is not None:
        values["nte_updates"] = updates
    backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
    return backend


def _patcher_xml(version: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8" ?>\n<config>\n'
        "    <LocalBranch>PC_150</LocalBranch>\n"
        f"    <ResVersion>{version}</ResVersion>\n</config>\n"
    )


def _write(path, text: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")


def _installed(tmp_path, nadare_version: str, updates: str | None = None):
    backend = _backend(tmp_path, updates)
    _write(backend.install_dir() / nte.EXE, b"MZ")
    backend._write_version_file(nadare_version, "nte")
    return backend


def test_nadare_installs_and_updates_by_default():
    from nadare.backends.nte_updates import NADARE, OPTION

    assert OPTION.default == NADARE
    assert NteDirectBackend.install_choice_sizes  # the voice language is asked again


RECORDS = "NTEGlobal/UserData/Patcher/PatcherSDK"


def _launcher_records(backend, version: str | None, folder: str = RECORDS) -> dict[str, bytes]:
    """The launcher's version record (unless ``None``) and its file list."""
    root = backend.install_dir() / folder
    if version is not None:
        _write(root / "config.xml", _patcher_xml(version))
    _write(root / "ResList.xml", b"PatcherXML0 list")
    _write(root / "tmp" / "client.xml", b"status")
    return _tree(root)


def _tree(root) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("updates", [None, "nadare", "launcher"])
def test_every_record_of_an_older_version_is_moved_aside_not_deleted(tmp_path, updates):
    # The file list alone makes the launcher delete each file that differs from it.
    backend = _installed(tmp_path, "1.6.2", updates)
    before = _launcher_records(backend, "1.5.12")

    moved = backend._retire_stale_launcher_record()

    records = backend.install_dir() / RECORDS
    assert not records.exists()
    assert moved is not None and moved.parent == records.parent
    assert _tree(moved) == before


@pytest.mark.parametrize("config", [None, "<config", "<config></config>"])
def test_a_file_list_without_its_version_record_is_moved_aside(tmp_path, config):
    # What 0.1.0b43 left behind: it renamed config.xml and kept the old file list.
    backend = _installed(tmp_path, "1.6.4")
    _launcher_records(backend, None)
    if config is not None:
        _write(backend.install_dir() / PATCHER, config)
    assert backend._retire_stale_launcher_record() is not None
    assert not (backend.install_dir() / RECORDS).exists()


def test_the_launcher_does_not_open_over_records_that_cannot_be_moved(tmp_path, monkeypatch):
    backend = _installed(tmp_path, "1.6.4")
    before = _launcher_records(backend, "1.5.12")
    monkeypatch.setattr(
        nte_launcher, "ensure_launcher", lambda root, **_kw: nte_launcher.launcher_path(root)
    )

    def refuse(self, target):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(type(tmp_path), "rename", refuse)
    with pytest.raises(BackendError, match="delete"):
        backend._direct_argv(backend.install_dir() / nte.EXE)
    assert _tree(backend.install_dir() / RECORDS) == before


def _sync_until_the_first_write(backend, monkeypatch, version: str) -> list[bool]:
    """Run the real sync; at its first write note whether the records are there, then stop."""
    seen: list[bool] = []

    def patches(self, *_args, **_kwargs):
        seen.append((backend.install_dir() / RECORDS).exists())
        return ()

    def sync(*_args, **_kwargs):
        seen.append((backend.install_dir() / RECORDS).exists())
        raise directdl.DirectError("stop here")

    plan = directdl.Plan(version=version, files=[], game_tag="nte")
    monkeypatch.setattr(NteDirectBackend, "_load_manifest", lambda self: plan)
    monkeypatch.setattr(NteDirectBackend, "_refuse_if_running", lambda self, _what: None)
    monkeypatch.setattr(NteDirectBackend, "_refuse_if_no_space", lambda self: None)
    monkeypatch.setattr(NteDirectBackend, "_apply_update_patches", patches)
    monkeypatch.setattr(directdl, "sync", sync)
    with pytest.raises(BackendError):
        backend._sync_direct()
    return seen


@pytest.mark.parametrize("version", ["1.5.12", "1.6.4"])
def test_nadare_moves_the_records_before_it_changes_a_game_file(tmp_path, monkeypatch, version):
    # A repair at the same version replaces files too, and a cancelled update leaves a mix.
    backend = _installed(tmp_path, version)
    _launcher_records(backend, version)
    seen = _sync_until_the_first_write(backend, monkeypatch, "1.6.4")
    assert seen and not any(seen)
    assert not (backend.install_dir() / RECORDS).exists()


@pytest.mark.parametrize("marked", [False, True])
def test_records_that_cannot_be_moved_change_nothing(tmp_path, monkeypatch, marked):
    backend = _installed(tmp_path, "1.6.4")
    before = _launcher_records(backend, "1.6.4")
    if marked:
        DirectBackend._write_install_marker(backend)

    def refuse(self, target):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(type(tmp_path), "rename", refuse)
    assert _sync_until_the_first_write(backend, monkeypatch, "1.6.4") == []
    assert _tree(backend.install_dir() / RECORDS) == before
    assert backend._install_marker_path().exists() is marked


def test_a_first_install_has_no_records_to_move(tmp_path):
    backend = _backend(tmp_path)
    assert backend._move_launcher_records("first install") is None


@pytest.mark.parametrize("folder", ["fhd", "hd"])
def test_nadare_writes_nothing_into_an_edition_folder_set_as_the_game_folder(
    tmp_path, monkeypatch, folder
):
    backend = _backend(tmp_path)
    root = backend.install_dir() / folder
    _write(root / nte.EXE, b"MZ")
    (root.parent / "NTEGlobal").mkdir(parents=True)
    monkeypatch.setattr(NteDirectBackend, "install_dir", lambda self: root)
    assert _sync_until_the_first_write(backend, monkeypatch, "1.6.4") == []
    assert not backend._install_marker_path().exists()


def test_two_moves_in_one_second_keep_both(tmp_path, monkeypatch):
    backend = _installed(tmp_path, "1.6.4")
    monkeypatch.setattr("nadare.backends.nte_updates.time.time", lambda: 1000.0)
    moved = []
    for _ in range(2):
        _launcher_records(backend, "1.5.12")
        moved.append(backend._retire_stale_launcher_record())
    assert None not in moved and moved[0] != moved[1] and all(m.is_dir() for m in moved)


@pytest.mark.parametrize("launcher_version", ["1.6.2", "1.6.3"])
def test_a_launcher_record_as_new_or_newer_stays(tmp_path, launcher_version):
    backend = _installed(tmp_path, "1.6.2")
    _write(backend.install_dir() / PATCHER, _patcher_xml(launcher_version))
    assert backend._retire_stale_launcher_record() is None
    assert (backend.install_dir() / PATCHER).is_file()


def test_no_launcher_record_or_no_nadare_record_moves_nothing(tmp_path):
    backend = _installed(tmp_path, "1.6.2")
    assert backend._retire_stale_launcher_record() is None
    fresh = _backend(tmp_path / "fresh")
    _write(fresh.install_dir() / PATCHER, _patcher_xml("1.5.12"))
    assert fresh._retire_stale_launcher_record() is None
    assert (fresh.install_dir() / PATCHER).is_file()


def test_opening_the_launcher_moves_a_stale_record_first(tmp_path, monkeypatch):
    backend = _installed(tmp_path, "1.6.2")
    _write(backend.install_dir() / PATCHER, _patcher_xml("1.5.12"))
    settings = backend.install_dir() / "NTEGlobal/UserData/Config/Config.ini"
    _write(settings, "[GENERAL]\npreviousGameExist=0\n")
    monkeypatch.setattr(
        nte_launcher, "ensure_launcher", lambda root, **_kw: nte_launcher.launcher_path(root)
    )
    argv = backend._direct_argv(backend.install_dir() / nte.EXE)
    assert argv[1] == "/launcher"
    assert settings.read_bytes() == b"[GENERAL]\n"
    assert not (backend.install_dir() / PATCHER).exists()


def test_a_version_the_launcher_installed_is_the_whole_game(tmp_path, monkeypatch):
    backend = _installed(tmp_path, "1.5.12", "launcher")
    _write(backend.install_dir() / PATCHER, _patcher_xml("1.6.2"))
    monkeypatch.setattr(backend, "_launcher_running", lambda: False)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)

    backend._adopt_after_launcher_exit()

    data = json.loads(backend._version_path().read_text())
    assert data["version"] == "1.6.2"
    assert data[nte_voices.FULL_GAME_KEY] is True


def _fhd_install(backend, version="1.5.12"):
    _write(backend.install_dir() / "fhd" / nte.EXE, b"MZ")
    _write(backend.install_dir() / FHD_PATCHER, _patcher_xml(version))


def test_a_launcher_install_in_its_own_folder_counts_as_installed(tmp_path, monkeypatch):
    backend = _backend(tmp_path, "launcher")
    monkeypatch.setattr(backend, "_launcher_running", lambda: False)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
    _fhd_install(backend)

    status = backend.status()

    assert status.state == "installed"
    assert status.version == "1.5.12"
    assert backend.direct_target() == backend.install_dir() / "fhd" / nte.EXE


def test_an_install_at_the_top_wins_over_an_fhd_folder(tmp_path):
    backend = _backend(tmp_path)
    for root in ("", "fhd"):
        _write(backend.install_dir() / root / nte.EXE, b"MZ")
    assert backend.direct_target() == backend.install_dir() / nte.EXE


def test_the_record_of_the_launchers_own_folder_stays(tmp_path):
    # Nadare never writes there, so the launcher's record of it is right.
    backend = _backend(tmp_path)
    _fhd_install(backend, "1.5.12")
    backend._write_version_file("1.6.2", backend.game_tag)
    assert backend._retire_stale_launcher_record() is None
    assert (backend.install_dir() / FHD_PATCHER).is_file()


def test_old_records_beside_the_launchers_own_folder_stay(tmp_path):
    backend = _backend(tmp_path)
    _fhd_install(backend, "1.5.12")
    before = _launcher_records(backend, "1.5.12")
    backend._write_version_file("1.6.2", backend.game_tag)
    assert backend._retire_stale_launcher_record() is None
    assert _tree(backend.install_dir() / RECORDS) == before


def test_records_without_a_file_list_or_version_stay(tmp_path):
    # Nothing there tells the launcher which files to delete.
    backend = _installed(tmp_path, "1.6.4")
    _write(backend.install_dir() / RECORDS / "tmp" / "client.xml", b"status")
    assert backend._retire_stale_launcher_record() is None
    assert (backend.install_dir() / RECORDS / "tmp" / "client.xml").is_file()


@pytest.mark.parametrize("updates", [None, "launcher"])
def test_nadare_does_not_repair_files_the_launcher_keeps_in_its_folder(tmp_path, updates):
    backend = _backend(tmp_path, updates)
    _fhd_install(backend)

    status = backend.status()
    assert status.data["can_repair"] is False
    assert status.data["can_quick_check"] is False
    with pytest.raises(BackendError, match="Repair Files"):
        backend.repair()
    with pytest.raises(BackendError, match="Repair Files"):
        backend.verify(quick=True)
