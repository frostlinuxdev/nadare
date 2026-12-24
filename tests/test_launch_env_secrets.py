# SPDX-License-Identifier: GPL-3.0-or-later
"""#811: a Steam launch does not hand credential-looking variables to what it starts.

Wine/Proton games already went through ``process.sanitize_game_env``; a Steam client
that Nadare starts got Nadare's whole environment (``AWS_*``, ``*_TOKEN`` ...).
"""

from __future__ import annotations

from _backend_helpers import make_context, write_exe

from nadare.backends import steam as steam_mod
from nadare.backends.steam import SteamBackend


def _capture(monkeypatch, module):
    seen: dict = {}

    def fake_stream(argv, env, **kwargs):
        seen["env"] = dict(env)
        return 0

    monkeypatch.setattr(module, "stream", fake_stream)
    return seen


def test_a_steam_launch_drops_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("CZN_REFRESH", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture(monkeypatch, steam_mod)
    binary = write_exe(tmp_path / "steam", "#!/bin/sh\n")
    ctx = make_context(tmp_path, "steam", {"steam_app_id": "12345", "steam_binary": str(binary)})
    backend = SteamBackend(ctx)
    backend._wait_for_game = lambda app_id: 0  # #1359's wait is tested in test_steam_launch_wait
    backend.launch()
    env = seen["env"]
    assert "CZN_REFRESH" not in env and "OPENAI_API_KEY" not in env
    assert env.get("HOME") == str(tmp_path)
