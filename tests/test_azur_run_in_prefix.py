# SPDX-License-Identifier: GPL-3.0-or-later
"""Azur Promilia runs a third-party exe in its own prefix (CPDD)."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import azurpromilia


@pytest.fixture(autouse=True)
def _runner_ready(monkeypatch):
    """The runner is set up and Wine has ended (tested in test_b29_final_review)."""
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)


def test_run_in_prefix_uses_the_games_prefix_command(tmp_path, monkeypatch):
    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    seen = {}
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: (["umu-run", *args], {"WINEPREFIX": "p"})
    )

    def fake_stream(cmd, env, on_line=None, cancel=None, cwd=None, **kw):
        seen.update(cmd=cmd, env=env, cwd=cwd, cancel=cancel)
        return 7

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)
    code = backend.run_in_prefix(["/c/x/tool.exe"], tmp_path)
    assert code == 7
    assert seen["cmd"] == ["umu-run", "/c/x/tool.exe"]
    assert seen["env"] == {"WINEPREFIX": "p", "STEAM_COMPAT_INSTALL_PATH": str(tmp_path.parent)}
    assert seen["cwd"] == tmp_path


def test_on_start_runs_after_the_prefix_command_is_ready(tmp_path, monkeypatch):
    """The runtime copy happens while the command is built; CPDD's window opens after."""
    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    order = []
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args: order.append("command") or (args, {})
    )
    monkeypatch.setattr(
        azurpromilia, "stream", lambda *a, **k: order.append("stream") or 0
    )
    backend.run_in_prefix(["x.exe"], tmp_path, on_start=lambda: order.append("start"))
    assert order == ["command", "start", "stream"]
