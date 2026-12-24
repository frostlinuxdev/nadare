# SPDX-License-Identifier: GPL-3.0-or-later
"""#973: the generic Wine game uses a managed umu.

``status()`` of the generic Wine game accepts an installed managed umu, but the launch used it
only when 32-bit host libraries were missing; with complete libraries Play failed with
"umu-run not found" although status said ready.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import wine as wine_mod
from nadare.backends.wine import WineBackend
from nadare.core import umu


def _wine_backend(tmp_path: Path, monkeypatch) -> tuple[WineBackend, Path]:
    proton = tmp_path / "Proton"
    proton.mkdir()
    (proton / "proton").write_text("")
    game = tmp_path / "game"
    write_exe(game / "game.exe", "MZ")
    backend = WineBackend(
        make_context(
            tmp_path,
            "wine",
            {
                "install_dir": str(game),
                "exe_name": "game.exe",
                "prefix": str(tmp_path / "prefix"),
                "proton_runner": str(proton),
            },
        )
    )
    monkeypatch.setattr(backend, "_runner_path", lambda runner: proton)
    monkeypatch.setattr(wine_mod.shutil, "which", lambda name, *a, **k: None)
    monkeypatch.setattr(wine_mod.sandbox, "in_flatpak", lambda: False)
    monkeypatch.setattr(umu, "ensure_managed", lambda **k: pytest.fail("must not download"))
    return backend, game / "game.exe"


def test_an_installed_managed_umu_is_used_with_complete_libraries(tmp_path, monkeypatch):
    backend, target = _wine_backend(tmp_path, monkeypatch)
    managed = write_exe(tmp_path / "managed-umu", "#!/usr/bin/python3\n")
    monkeypatch.setattr(umu, "managed", lambda: managed)
    assert backend._runtime_error() is None
    argv, _env, _prefix, built_target = backend.build()
    assert argv == [str(managed), str(built_target)]


def test_without_any_umu_status_is_fine_and_a_failed_setup_explains(tmp_path, monkeypatch):
    """#1338: no umu yet is not a status error (launch installs Nadare's own); only a setup
    that really fails stops the launch, with what to do, never a plain `proton run`."""
    backend, _target = _wine_backend(tmp_path, monkeypatch)
    monkeypatch.setattr(umu, "managed", lambda: None)
    assert backend._runtime_error() is None

    def offline(**kwargs):
        raise umu.UmuError("offline")

    monkeypatch.setattr(umu, "ensure_managed", offline)
    with pytest.raises(Exception, match="umu-launcher"):
        backend.build()
