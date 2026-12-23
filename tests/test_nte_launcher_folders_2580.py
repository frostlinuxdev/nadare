# SPDX-License-Identifier: GPL-3.0-or-later
"""#2580: the folders Perfect World's launcher keeps NTE in.

A launcher from 1.0.8 on installs each edition in a folder of its own (``fhd`` for UHD, ``hd``
for HD) with a record of its own. Nadare must find the game there, show the version that
launcher installed, and leave the files to it: an update or repair by Nadare would download a
second copy of the game into the older folder.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import NteDirectBackend
from nadare.backends.nte_updates import (
    forget_missing_install,
    launcher_version,
    own_folder,
    patcher_config,
)
from nadare.core import librarywalk
from nadare.core.backends import BackendError
from nadare.core.config import Config
from nadare.core.libraries import GameSpec
from nadare.core.sources import nte

TOP_RECORD = "NTEGlobal/UserData/Patcher/PatcherSDK/config.xml"
LAUNCHER_CONFIG = "NTEGlobal/UserData/Config/Config.ini"


@pytest.fixture(autouse=True)
def _own_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.fixture
def make(tmp_path, monkeypatch):
    def build(updates: str | None = None) -> NteDirectBackend:
        values = {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "prefix")}
        if updates is not None:
            values["nte_updates"] = updates
        backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
        monkeypatch.setattr(backend, "_launcher_running", lambda: False)
        monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
        return backend

    return build


def _write(path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


def _record(root, folder: str, version: str) -> None:
    name = f"NTEGlobal/UserData/Patcher/{folder}/PatcherSDK/config.xml" if folder else TOP_RECORD
    _write(root / name, f"<config><ResVersion>{version}</ResVersion></config>")


def _edition(root, folder: str, version: str = "1.6.4") -> None:
    _write(root / folder / nte.EXE, b"MZ")
    _record(root, folder, version)


@pytest.mark.parametrize("folder", ["fhd", "hd"])
@pytest.mark.parametrize("updates", [None, "nadare", "launcher"])
def test_each_edition_counts_as_installed_with_the_launchers_version(make, folder, updates):
    backend = make(updates)
    root = backend.install_dir()
    _edition(root, folder, "1.6.3")

    status = backend.status()

    assert own_folder(root) == folder
    assert backend.direct_target() == root / folder / nte.EXE
    assert (status.state, status.version) == ("installed", "1.6.3")


@pytest.mark.parametrize("folder", ["fhd", "hd"])
def test_a_record_left_in_the_older_folder_does_not_hide_the_edition(make, folder):
    backend = make()
    root = backend.install_dir()
    _record(root, "", "1.5.12")
    _edition(root, folder, "1.6.4")

    assert own_folder(root) == folder
    assert launcher_version(root) == "1.6.4"
    assert backend.status().state == "installed"


def test_the_game_in_the_older_folder_stays_the_one_nadare_uses(make):
    root = make().install_dir()
    _edition(root, "", "1.6.4")
    _edition(root, "fhd", "1.6.4")
    assert own_folder(root) is None
    assert patcher_config(root) == root / TOP_RECORD


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("[MulClient]\nCategory=hd\n", "hd"),
        ("[MulClient]\r\nCategory=fhd\r\n", "fhd"),
        ("\ufeff[MulClient]\nCategory = hd\n", "hd"),
        ("[MulClient]\nCategory=../x\n", "fhd"),
        ("[Other]\nCategory=hd\n", "fhd"),
        ("not an ini file\x00\xff", "fhd"),
        (None, "fhd"),
    ],
)
def test_with_both_editions_the_one_picked_in_the_launcher_counts(make, config, expected):
    root = make().install_dir()
    _edition(root, "fhd")
    _edition(root, "hd")
    if config is not None:
        _write(root / LAUNCHER_CONFIG, config)
    assert own_folder(root) == expected


def test_the_picked_edition_must_be_installed(make):
    root = make().install_dir()
    _edition(root, "fhd")
    _write(root / LAUNCHER_CONFIG, "[MulClient]\nCategory=hd\n")
    assert own_folder(root) == "fhd"


@pytest.mark.parametrize("folder", ["fhd", "hd"])
@pytest.mark.parametrize("updates", [None, "nadare"])
def test_nadare_never_writes_a_second_copy_beside_the_launchers(make, monkeypatch, folder, updates):
    backend = make(updates)
    _edition(backend.install_dir(), folder, "1.6.3")
    backend._write_latest("1.6.4")
    monkeypatch.setattr(backend, "_sync_direct", lambda: pytest.fail("Nadare synced"))

    status = backend.status()

    assert not status.data.get("update_available")
    assert status.data["updates_by_launcher"] is True
    assert status.data["can_repair"] is False
    assert status.data["can_quick_check"] is False
    for act in (backend.update, backend.install, backend.repair, backend.verify):
        with pytest.raises(BackendError, match="launcher"):
            act()


def test_the_launchers_version_replaces_a_newer_one_nadare_recorded_for_the_old_folder(make):
    backend = make()
    backend.install_dir().mkdir(parents=True)
    backend._write_version_file("1.6.4", "nte")
    _edition(backend.install_dir(), "hd", "1.6.3")
    assert backend.status().version == "1.6.3"


def test_an_unfinished_nadare_update_of_the_older_folder_does_not_count_for_the_edition(make):
    backend = make()
    _edition(backend.install_dir(), "fhd", "1.6.4")
    _write(backend._install_marker_path(), "update from 1.5.12 to 1.6.4\n")
    assert backend.status().state == "installed"
    assert backend.status().version == "1.6.4"


@pytest.mark.parametrize("launcher", [True, False])
@pytest.mark.parametrize("folder", ["fhd", "hd"])
def test_the_library_scan_offers_the_launchers_folder_not_one_edition(tmp_path, folder, launcher):
    # With the edition as the game folder Nadare would update it without the launcher's records.
    root = tmp_path / "Library" / "NTE"
    _write(root / folder / nte.EXE, b"MZ")
    if launcher:
        _record(root, folder, "1.6.4")
    spec = GameSpec("direct-nte", "Neverness to Everness", (nte.EXE,))
    config = Config.load(tmp_path / "config.json")
    found = librarywalk.find(config, tmp_path / "Library", [spec])
    assert [game.install_dir for game in found] == [root if launcher else root / folder]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            b"[GENERAL]\r\nMain=1\r\npreviousGameExist=0\r\nX=\xff\r\n[MulClient]\r\nCategory=fhd\r\n",
            b"[GENERAL]\r\nMain=1\r\nX=\xff\r\n[MulClient]\r\nCategory=fhd\r\n",
        ),
        (b"[GENERAL]\npreviousGameExist = 0", b"[GENERAL]\n"),
        (b"[GENERAL]\npreviousGameExist=1\n", b"[GENERAL]\npreviousGameExist=1\n"),
        (b"[A]\npreviousGameExist=0\n", b"[A]\npreviousGameExist=0\n"),
        (b"[GENERAL]\nMain=1\n", b"[GENERAL]\nMain=1\n"),
    ],
)
def test_the_launcher_looks_for_a_game_at_the_top_again(tmp_path, before, after):
    # Opened while the game files were gone, it noted "no older install" and from then on only
    # looked in fhd: a repaired game was offered as a new download.
    root = tmp_path / "nte"
    _write(root / nte.EXE, b"x")
    _write(root / LAUNCHER_CONFIG, before)
    forget_missing_install(root)
    assert (root / LAUNCHER_CONFIG).read_bytes() == after


@pytest.mark.parametrize("present", [(), ("hd/" + nte.EXE,), (nte.EXE, "fhd/" + nte.EXE)])
def test_the_note_stays_when_the_launcher_has_its_own_copy_or_nothing_is_at_the_top(
    tmp_path, present
):
    root = tmp_path / "nte"
    for path in present:
        _write(root / path, b"x")
    _write(root / LAUNCHER_CONFIG, b"[GENERAL]\npreviousGameExist=0\n")
    forget_missing_install(root)
    assert (root / LAUNCHER_CONFIG).read_bytes() == b"[GENERAL]\npreviousGameExist=0\n"


def test_no_launcher_settings_are_made_up(tmp_path):
    root = tmp_path / "nte"
    _write(root / nte.EXE, b"x")
    forget_missing_install(root)
    assert not (root / LAUNCHER_CONFIG).exists()
