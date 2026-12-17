# SPDX-License-Identifier: GPL-3.0-or-later
import os
import sys

import pytest
from _backend_helpers import make_context

from nadare.backends import azurpromilia as azur
from nadare.core import diewithparent, sandboxed


@pytest.mark.parametrize("outer", [
    [], ["bwrap", "--"], ["helper", "flatpak-spawn", "--sandbox", "--env-fd=3", "--"],
])
def test_azur_game_child_only(tmp_path, monkeypatch, outer):
    ctx = make_context(tmp_path, azur.KIND, {})
    game = azur.AzurPromiliaBackend(ctx)
    option = next(o for o in game.options if o.key == "disable_thp")
    assert option.default is False
    monkeypatch.setattr(sandboxed.SandboxMixin, "_secure_wrap",
                        lambda self, argv, env, **kw: (outer + argv, env))
    original = ["umu-run", "game.exe"]
    assert game._secure_wrap(original, {})[0] == outer + original
    ctx.profile["disable_thp"] = "false"
    assert game._secure_wrap(original, {})[0] == outer + original
    ctx.profile["disable_thp"] = True
    assert game._secure_wrap(original, {}, subject="patcher")[0] == outer + original
    helper = [sys.executable, "-m", diewithparent.__name__, "--disable-thp"]
    expected = outer + helper + original if "flatpak-spawn" in outer else helper + outer + original
    assert game._secure_wrap(original, {})[0] == expected


@pytest.mark.parametrize("mode", ["[always] madvise never", "always madvise [never]"])
def test_child_applies_thp_before_exec(monkeypatch, mode, capsys):
    calls = []
    monkeypatch.setattr(diewithparent, "_thp_mode", lambda: mode)
    monkeypatch.setattr(diewithparent, "_disable_thp", lambda: calls.append("prctl") or True)
    monkeypatch.setattr(os, "execvp", lambda exe, args: calls.append(exe))
    diewithparent.main(["--disable-thp", "runner"])
    assert calls == (["runner"] if "[never]" in mode else ["prctl", "runner"])
    assert ("never" if "[never]" in mode else "disabled") in capsys.readouterr().err


def test_thp_call(monkeypatch):
    from types import SimpleNamespace

    calls = []
    libc = SimpleNamespace(prctl=lambda *args: calls.append(args) or 0)
    monkeypatch.setattr(diewithparent.ctypes, "CDLL", lambda *a, **kw: libc)
    assert diewithparent._disable_thp()
    assert calls == [(41, 1, 0, 0, 0)]
