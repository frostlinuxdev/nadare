# SPDX-License-Identifier: GPL-3.0-or-later
"""NTE and ToF: no Update/Repair while Perfect World's launcher runs (audit 11-30, P11 F1).

The launcher Nadare starts for NTE and ToF patches the game files in place, the same as
Strinova's. Strinova refused to install, update or repair while its launcher ran; NTE and ToF
only looked for the game, so two writers could work on the same ~86-130 GB of files. The
launcher still does not count as "Playing" (#1609): this guard is for writes only.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends import winegame
from nadare.backends.direct import NteDirectBackend
from nadare.backends.direct_tof import TofBackend
from nadare.core.backends import BackendError

CASES = [(NteDirectBackend, "NTEGlobalLauncher.exe"), (TofBackend, "HottaLauncher.exe")]


def _backend(cls, tmp_path, monkeypatch, running: set[str]):
    backend = cls(make_context(tmp_path, cls.kind))
    write_exe(backend.direct_target())
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
    monkeypatch.setattr(
        winegame,
        "scan_pids",
        lambda query: [4242] if running & set(query.names or ()) else [],
    )
    return backend


@pytest.mark.parametrize("cls,launcher", CASES)
def test_update_is_refused_while_the_publisher_launcher_runs(tmp_path, monkeypatch, cls, launcher):
    backend = _backend(cls, tmp_path, monkeypatch, {launcher})
    with pytest.raises(BackendError, match="launcher"):
        backend._refuse_if_running("updating it")


@pytest.mark.parametrize("cls,launcher", CASES)
def test_nothing_running_lets_the_update_go(tmp_path, monkeypatch, cls, launcher):
    backend = _backend(cls, tmp_path, monkeypatch, set())
    backend._refuse_if_running("updating it")


@pytest.mark.parametrize("cls,launcher", CASES)
def test_the_launcher_alone_is_still_not_playing(tmp_path, monkeypatch, cls, launcher):
    backend = _backend(cls, tmp_path, monkeypatch, {launcher})
    assert launcher not in cls.game_process_names
    assert not backend._game_running()
