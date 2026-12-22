# SPDX-License-Identifier: GPL-3.0-or-later

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from _backend_helpers import make_context

from nadare import app
from nadare.backends import wine
from nadare.backends.direct import NteDirectBackend
from nadare.backends.winegame_parts import launching
from nadare.core import runlock, sandbox


@pytest.mark.parametrize("generic", [True, False], ids=["wine", "nte"])
def test_stop_reports_peer_result(tmp_path, monkeypatch, capsys, generic):
    prefix = tmp_path / "Ana's 雪"
    kind, cls, module = (
        ("wine", wine.WineBackend, wine) if generic else ("direct-nte", NteDirectBackend, launching)
    )
    profile = {"prefix": str(prefix), "install_dir": str(tmp_path / "game")}
    caller = cls(make_context(tmp_path, kind, profile, "caller"))
    owner = cls(make_context(tmp_path, kind, profile, "owner"))
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(app, "create_backend", lambda *a, **kw: caller)
    monkeypatch.setattr(caller, "status", lambda: SimpleNamespace(running=False))
    monkeypatch.setattr(caller, "launcher_open", lambda: False, raising=False)
    monkeypatch.setattr(caller, "_patterns", lambda: "caller")
    monkeypatch.setattr(owner, "_patterns", lambda: "owner")
    monkeypatch.setattr(module, "scan_pids", lambda who: [321] if who == "owner" else [])
    stopped = []
    if generic:
        monkeypatch.setattr(wine, "sweep_pids", lambda pids, _scan: stopped.extend(pids))
    else:
        monkeypatch.setattr(owner, "_stop_game_processes", stopped.extend)

    def stop():
        return app._run_backend_command(SimpleNamespace(command="stop"), None, "game", None, None)

    with ThreadPoolExecutor(1) as pool:
        with owner._run_lock():
            result = pool.submit(stop)
            deadline = time.monotonic() + 3
            while not owner.ctx.cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.01)
        assert stopped == [321]
        assert result.result() == 0
        assert "game: stopped" in capsys.readouterr().out

        # A b42 peer clears the next request without replying.
        for running in (False, True):
            monkeypatch.setattr(
                caller, "status", lambda value=running: SimpleNamespace(running=value)
            )
            with runlock.hold(prefix):
                result = pool.submit(stop)
                deadline = time.monotonic() + 3
                while not runlock.stop_requested(prefix) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert runlock.stop_requested(prefix)
            assert result.result() == (0 if running else 1)
            expected = "game: stopped" if running else "game: not running"
            assert expected in capsys.readouterr().out
