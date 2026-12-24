# SPDX-License-Identifier: GPL-3.0-or-later
"""#2601: work in a Wine prefix is done when Wine is done, and a failed start leaves nothing."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context
from test_steam_wiring import E7, _e7_tree, _Edges

from nadare.backends import direct_strinova, webview2_signin, winegame
from nadare.backends.czn import CznBackend
from nadare.backends.winegame_parts import installer as installer_part
from nadare.backends.winegame_parts import launching as launching_part
from nadare.core.backends import BackendError
from nadare.gui import steam_wiring

DIRECT = ["/runners/ge/proton", "run"]


def _strinova(tmp_path, monkeypatch, sandboxed):
    game = direct_strinova.StrinovaBackend(
        make_context(tmp_path, "direct-strinova", {"prefix": str(tmp_path / "prefix")})
    )
    order = []
    monkeypatch.setattr(game, "secure_mode_enabled", lambda: sandboxed)
    monkeypatch.setattr(
        game, "_prefix_command", lambda args, *a, **k: ([*DIRECT, *args], {"INNER": "1"})
    )
    monkeypatch.setattr(game, "_wrap_prefix_run", lambda c, e, *a, **k: (["bwrap", *c], {}))
    monkeypatch.setattr(game, "_secure_wrap", lambda c, e, *a, **k: (["bwrap", *c], {}))
    monkeypatch.setattr(game, "_cleanup_sandbox", lambda: order.append("cleanup"))
    monkeypatch.setattr(
        game,
        "_wait_for_direct_proton",
        lambda argv, env: order.append(("wait", argv[:2], env)),
    )
    return game, order


WAIT = ("wait", DIRECT, {"INNER": "1"})


@pytest.mark.parametrize("sandboxed", [False, True])
def test_the_webview2_installer_is_waited_for(tmp_path, monkeypatch, sandboxed):
    game, order = _strinova(tmp_path, monkeypatch, sandboxed)
    monkeypatch.setattr(webview2_signin, "stream", lambda *a, **k: order.append("run") or 0)
    monkeypatch.setattr(
        webview2_signin.webview2, "ensure", lambda prefix, **k: k["run_in_prefix"](["setup.exe"])
    )
    game._ensure_webview2()
    assert order == ["run", WAIT, *(["cleanup"] if sandboxed else [])]


def test_the_publishers_installer_is_waited_for_before_its_sandbox_goes(tmp_path, monkeypatch):
    game, order = _strinova(tmp_path, monkeypatch, True)
    monkeypatch.setattr(installer_part, "stream", lambda *a, **k: order.append("run") or 0)
    assert game._run_installer(tmp_path / "setup.exe") == 0
    assert order == ["run", WAIT, "cleanup"]


def test_the_steam_webview2_install_is_waited_for(tmp_path, monkeypatch):
    root, _prefix, _proton = _e7_tree(tmp_path)
    edges = _Edges(monkeypatch)
    waited = []
    monkeypatch.setattr(
        steam_wiring.protoncmd,
        "wait_for_direct_proton",
        lambda argv, env, info: waited.append((argv, len(edges.spawned))),
    )
    assert steam_wiring.install_webview2(E7, root=root, run_env={"DISPLAY": ":0"}).ok
    assert waited == [(edges.spawned[0][0], 1)]


@pytest.mark.parametrize("existing", ["none", "empty", "files"])
def test_a_failed_wineboot_is_not_taken_for_a_finished_prefix(tmp_path, monkeypatch, existing):
    prefix = tmp_path / "prefix"
    game = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(prefix)}))
    game._creating_prefix = True
    if existing != "none":
        prefix.mkdir()
    if existing == "files":
        (prefix / "mine.txt").write_text("keep")

    def half(argv):
        (prefix / "drive_c" / "windows").mkdir(parents=True)
        (prefix / "system.reg").write_text("half")
        return 1

    monkeypatch.setattr(game, "_run_in_prefix", half)
    with pytest.raises(BackendError, match="prefix creation failed"):
        game._ensure_prefix()
    if existing == "none":
        assert not prefix.exists()
    elif existing == "empty":
        assert list(prefix.iterdir()) == []
    else:
        assert (prefix / "mine.txt").read_text() == "keep"


@pytest.mark.parametrize("left", ["nothing", "empty", "registry"])
@pytest.mark.parametrize("sandboxed", [False, True])
def test_wineboot_runs_in_the_sandbox_on_a_prefix_a_game_has_used(
    tmp_path, monkeypatch, left, sandboxed
):
    """A game can rename ``drive_c``, point ``dosdevices/c:`` at it and leave its own start-up
    programs in the registry: wineboot starts those (#2724)."""
    game, order = _strinova(tmp_path, monkeypatch, sandboxed)
    game._creating_prefix = True
    prefix = game.prefix()
    if left != "nothing":
        prefix.mkdir()
    if left == "registry":
        (prefix / "system.reg").write_text("WINE REGISTRY Version 2\n")
    commands = []

    def boot(argv, env, **_kw):
        commands.append(argv)
        (prefix / "drive_c").mkdir(parents=True)
        return 0

    monkeypatch.setattr(winegame, "stream", boot)
    monkeypatch.setattr(launching_part, "stream", boot)
    monkeypatch.setattr(game, "_run_vcredist", lambda **_k: None)
    assert game._ensure_prefix()
    boxed = sandboxed and left == "registry"
    assert commands == [[*(["bwrap"] if boxed else []), *DIRECT, "wineboot", "-u"]]
    assert order == [WAIT, *(["cleanup"] if boxed else [])]
