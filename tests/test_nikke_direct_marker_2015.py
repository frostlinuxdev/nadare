# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P04 F6 (#2015): a direct client download that failed before writing nikke.exe
leaves no update marker.

Left behind, the marker made every launcherless Play retry the 1.1 GB download first and refuse
the game when it failed again. A download cut after nikke.exe was written still leaves it
(tests/test_nikke_round4.py): that nikke.exe alone cannot tell a complete client.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import launcher as launcher_module
from nadare.backends.launcher import NikkeBackend
from nadare.core import railrepo


@pytest.fixture
def backend(tmp_path, monkeypatch):
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.delenv("NADARE_NIKKE_DIRECT", raising=False)
    prefix = tmp_path / "prefix"
    write_exe(prefix / "drive_c" / "NIKKE" / "Launcher" / "nikke_launcher.exe", "MZ")
    monkeypatch.setattr(launcher_module.nikke_source, "install_launcher", lambda *a, **k: None)
    values = {"prefix": str(prefix), "wine_binary": "/usr/bin/wine", "launcherless": True}
    return NikkeBackend(make_context(tmp_path, "launcher-nikke", values))


@pytest.mark.parametrize("error", [railrepo.RailError("rate limited"), OSError("disk")])
def test_a_failed_client_download_removes_the_marker(backend, monkeypatch, error):
    def fail(*_a, **_k):
        assert backend._update_marker().exists()  # written before the download starts
        raise error

    monkeypatch.setattr(launcher_module.nikke_source, "install_game", fail)
    assert backend._install_launcher_directly() is False
    assert not backend._update_marker().exists()


def test_a_finished_client_download_removes_the_marker(backend, monkeypatch):
    monkeypatch.setattr(launcher_module.nikke_source, "install_game", lambda *a, **k: None)
    assert backend._install_launcher_directly() is True
    assert not backend._update_marker().exists()
