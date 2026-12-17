# SPDX-License-Identifier: GPL-3.0-or-later
"""Zenless Zone Zero runs under its umu id, so every runner loads its fix (#1954).

umu-zenlesszonezero sets UMU_USE_STEAM=1 and WINE_DISABLE_VULKAN_OPWR=1. DW-Proton finds it by
the exe name; GE-Proton only by GAMEID. Checked 12-12 on an AMD node (3.4.0, sandboxed, 300 s,
no sign-in): GE-Proton11-15 without the id quit before 30 s, with it the game reached the
sign-in screen, as it did on DW-Proton 11.0-17 with and without it.
"""

import pytest
from _backend_helpers import make_context

from nadare.backends import direct


def _env(tmp_path, monkeypatch, extra=None, sandboxed=False):
    ctx = make_context(tmp_path, "direct-zzz", {"prefix": str(tmp_path / "pfx"), **(extra or {})})
    backend = direct.ZenlessBackend(ctx)
    monkeypatch.setattr(backend, "resolve_runner", lambda: ("/opt/proton", "proton"))
    monkeypatch.setattr("nadare.core.umu.system", lambda configured="umu-run": "/usr/bin/umu-run")
    return backend._prefix_command(["ZenlessZoneZero.exe"], sandboxed=sandboxed)[1]


@pytest.mark.parametrize("sandboxed", [False, True])
def test_zzz_sends_its_umu_id(tmp_path, monkeypatch, sandboxed):
    env = _env(tmp_path, monkeypatch, sandboxed=sandboxed)
    assert env["GAMEID"] == "umu-zenlesszonezero"
    assert env["UMU_ID"] == "umu-zenlesszonezero"


def test_a_profile_gameid_still_wins_for_zzz(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch, {"extra_env": {"GAMEID": "umu-x", "UMU_ID": "umu-x"}})
    assert env["GAMEID"] == "umu-x" and env["UMU_ID"] == "umu-x"
