# SPDX-License-Identifier: GPL-3.0-or-later
"""CZN repairs broken sign-in components before the update and session request."""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends.czn.backend import CznBackend
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled

_APP = "drive_c/Program Files (x86)/Microsoft/EdgeWebView/Application"
_KEY = (
    r"[Software\\Wow6432Node\\Microsoft\\EdgeUpdate\\Clients\\"
    r"{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}]"
)


def _files(prefix: Path, version: str = "155.0.4283.45") -> None:
    folder = prefix / _APP / version
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "msedgewebview2.exe").write_bytes(b"MZ")


def _register(prefix: Path, version: str = "155.0.4283.45") -> None:
    prefix.mkdir(parents=True, exist_ok=True)
    (prefix / "system.reg").write_text(f'WINE REGISTRY Version 2\n\n{_KEY} 1\n"pv"="{version}"\n')


@pytest.fixture
def play(tmp_path, monkeypatch):
    """A CZN backend whose launch is stubbed past the WebView2 check; records what ran."""
    ctx = make_context(tmp_path, "stove-czn", {"prefix": str(tmp_path / "prefix")})
    backend = CznBackend(ctx)
    seen: list[str] = []
    monkeypatch.delenv("CZN_SKIP_UPDATE", raising=False)
    monkeypatch.setattr(backend, "installed", lambda: True)
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(backend, "_run_module", lambda *a, **k: seen.append("update") or 0)
    monkeypatch.setattr(backend, "_restore_attempted", True)
    monkeypatch.setattr(backend, "_refresh_token", "token")
    monkeypatch.setattr(backend, "_mint_session", lambda: seen.append("mint") or 0)
    monkeypatch.setattr(backend, "_cleanup_stale_session", lambda: None)
    monkeypatch.setattr(backend, "_ensure_webview2", lambda: seen.append("download webview2"))
    monkeypatch.setattr(backend, "_ensure_stub", lambda: tmp_path / "stub")
    monkeypatch.setattr(backend, "_ensure_vcredist", lambda: None)
    monkeypatch.setattr(backend, "_prefix_command", lambda args, extra=None, **_kw: (["stub"], {}))
    monkeypatch.setattr(backend, "_stub_result", lambda log: "ok")
    monkeypatch.setattr(backend, "_stream", lambda cmd, env, **k: seen.append("game") or 0)
    backend.prefix().mkdir(parents=True, exist_ok=True)
    return backend, seen


@pytest.mark.parametrize("broken", ["missing", "unregistered", "no_files", "wrong_version"])
def test_play_repairs_webview2_before_launch(play, monkeypatch, broken):
    backend, seen = play
    if broken in {"unregistered", "wrong_version"}:
        _files(backend.prefix(), "150.0.0.1")
    if broken in {"no_files", "wrong_version"}:
        _register(backend.prefix())

    def repair():
        seen.append("repair")
        _files(backend.prefix())
        _register(backend.prefix())

    events = []
    backend.ctx.emit = events.append
    monkeypatch.setattr(backend, "_ensure_webview2", repair)
    assert backend.launch() == 0
    assert seen == ["repair", "update", "mint", "game"]
    assert any(e.kind == "step" and "WebView2" in e.message for e in events)


@pytest.mark.parametrize("raises", [True, False])
def test_failed_webview2_repair_stops_before_update_and_sign_in(play, monkeypatch, raises):
    backend, seen = play

    def repair():
        seen.append("repair")
        if raises:
            raise BackendError("offline")

    monkeypatch.setattr(backend, "_ensure_webview2", repair)
    with pytest.raises(BackendError, match="WebView2.*Repair files"):
        backend.launch()
    assert seen == ["repair"]


def test_cancel_during_webview2_repair_stops_play(play, monkeypatch):
    backend, seen = play
    monkeypatch.setattr(backend, "_ensure_webview2", backend.ctx.cancel.cancel)
    with pytest.raises(Cancelled):
        backend.launch()
    assert seen == []


def test_play_starts_the_game_when_webview2_is_installed_and_registered(play):
    backend, seen = play
    _files(backend.prefix())
    _register(backend.prefix())
    assert backend.launch() == 0
    assert seen == ["update", "mint", "game"]
