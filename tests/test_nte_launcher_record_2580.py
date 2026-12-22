# SPDX-License-Identifier: GPL-3.0-or-later
"""#2580: Perfect World's launcher and Nadare's record of the NTE install.

Play opens the launcher in either update mode. When Nadare updated the files past the version
the launcher recorded, the launcher's record is moved aside first, so the launcher checks every
file instead of patching files that already changed. A launcher that installed the game from
nothing keeps it in its own folder (``fhd/Client``, record under ``Patcher/fhd``); Nadare finds
it there and leaves repairing it to the launcher.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.backends import nte_voices
from nadare.backends.direct import NteDirectBackend
from nadare.core import nte_launcher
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


@pytest.mark.parametrize("updates", [None, "nadare", "launcher"])
def test_a_launcher_record_older_than_nadares_is_moved_aside_not_deleted(tmp_path, updates):
    backend = _installed(tmp_path, "1.6.2", updates)
    _write(backend.install_dir() / PATCHER, _patcher_xml("1.5.12"))

    moved = backend._retire_stale_launcher_record()

    record = backend.install_dir() / PATCHER
    assert not record.exists()
    assert moved is not None and moved.parent == record.parent
    assert moved.read_text(encoding="utf-8") == _patcher_xml("1.5.12")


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
    monkeypatch.setattr(
        nte_launcher, "ensure_launcher", lambda root, **_kw: nte_launcher.launcher_path(root)
    )
    argv = backend._direct_argv(backend.install_dir() / nte.EXE)
    assert argv[1] == "/launcher"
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


def test_the_launchers_fhd_record_is_read_and_moved_aside(tmp_path):
    backend = _backend(tmp_path)
    _fhd_install(backend, "1.5.12")
    backend._write_version_file("1.6.2", backend.game_tag)

    moved = backend._retire_stale_launcher_record()

    assert moved is not None and moved.parent == (backend.install_dir() / FHD_PATCHER).parent
    assert not (backend.install_dir() / FHD_PATCHER).exists()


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
