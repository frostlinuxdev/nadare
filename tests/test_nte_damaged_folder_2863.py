# SPDX-License-Identifier: GPL-3.0-or-later
"""#2863: the launcher's own ``fhd`` folder without its game program.

Nadare sees no install there, and Install would download a second copy of the game (over
80 GB) into the older folder beside it.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends.direct import NteDirectBackend
from nadare.core.backends import BackendError
from nadare.core.sources import nte

PAK = "Client/WindowsNoEditor/HT/Content/Paks/pakchunk0-Windows.pak"


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    synced: list[str] = []

    def build(edition: str = "uhd") -> tuple[NteDirectBackend, list[str]]:
        values = {
            "install_dir": str(tmp_path / "nte"),
            "prefix": str(tmp_path / "prefix"),
            "nte_edition": edition,
        }
        backend = NteDirectBackend(make_context(tmp_path, "direct-nte", values))
        monkeypatch.setattr(backend, "_launcher_running", lambda: False)
        monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
        monkeypatch.setattr(backend, "_sync_direct", lambda *a, **k: synced.append("sync"))
        return backend, synced

    return build


def _put(backend: NteDirectBackend, path: str) -> None:
    target = backend.install_dir() / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")


def test_install_refuses_a_second_copy_beside_the_damaged_folder(make):
    backend, synced = make()
    _put(backend, f"fhd/{PAK}")
    with pytest.raises(BackendError) as error:
        backend.install()
    assert not synced
    assert str(backend.install_dir() / "fhd") in str(error.value)
    assert "HTGame.exe" in str(error.value)


def test_an_empty_edition_folder_does_not_block_install(make):
    backend, synced = make()
    (backend.install_dir() / "fhd" / "Client").mkdir(parents=True)
    backend.install()
    assert synced


def test_launcher_records_alone_do_not_block_install(make):
    """The launcher makes records for an edition it never installed."""
    backend, synced = make()
    _put(backend, "NTEGlobal/UserData/Patcher/fhd/PatcherSDK/ResList.xml")
    backend.install()
    assert synced


def test_a_damaged_install_in_the_older_folder_is_still_repaired_by_install(make):
    backend, synced = make()
    _put(backend, PAK)
    _put(backend, f"fhd/{PAK}")
    backend.install()
    assert synced


def test_the_hd_edition_installs_into_its_own_folder(make):
    """Nadare's HD download goes into ``hd`` and completes what is there: no second copy."""
    backend, synced = make("hd")
    _put(backend, f"hd/{PAK}")
    _put(backend, f"fhd/{PAK}")
    backend.install()
    assert synced


def test_a_whole_edition_folder_is_the_launchers(make):
    backend, synced = make()
    _put(backend, f"fhd/{nte.EXE}")
    with pytest.raises(BackendError, match="Repair Files"):
        backend.install()
    assert not synced


def test_a_game_with_missing_files_is_not_called_uninstalled(make):
    """#2580: without its program the page read as if the whole game had to come again."""
    backend, _ = make()
    _put(backend, PAK)
    status = backend.status()
    assert status.state == "not_installed"
    assert "files are missing" in status.message
    assert "INSTALL" in status.message and "only" in status.message
    assert "not installed yet" not in status.message


def test_the_missing_files_message_is_about_the_chosen_edition(make):
    backend, _ = make("hd")
    _put(backend, f"hd/{PAK}")
    assert "files are missing" in backend.status().message


def test_an_empty_game_folder_is_not_installed(make):
    backend, _ = make()
    (backend.install_dir() / "Client").mkdir(parents=True)
    assert "not installed yet" in backend.status().message


def test_the_damaged_launcher_folder_is_named_before_install_is_pressed(make):
    backend, _ = make()
    _put(backend, f"fhd/{PAK}")
    message = backend.status().message
    assert str(backend.install_dir() / "fhd") in message and "HTGame.exe" in message


def test_the_status_says_how_much_of_the_game_is_still_here(make):
    """The install box needs the figure, not only the page's sentence (#2580)."""
    backend, _ = make()
    assert "kept_bytes" not in backend.status().data
    _put(backend, PAK)
    assert backend.status().data["kept_bytes"] == 1


def test_a_damaged_launcher_folder_is_not_counted_as_kept(make):
    """Install refuses there, so nothing of it is kept."""
    backend, _ = make()
    _put(backend, f"fhd/{PAK}")
    assert "kept_bytes" not in backend.status().data
