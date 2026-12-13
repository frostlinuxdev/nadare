# SPDX-License-Identifier: GPL-3.0-or-later
"""Silver Palace after a launcher update, with a file list that may be behind."""

from __future__ import annotations

import hashlib

import pytest
from _backend_helpers import make_context

from nadare.backends import winegame
from nadare.core import backends, directdl, gamefacts
from nadare.core.backends import BackendError
from nadare.core.sources import silverpalace as sp
from nadare.core.verification import VerifyResult

OLD = "1.0.0.0"
NEW = "1.0.1.0"
NEXT = "1.0.2.0"


@pytest.fixture
def game(tmp_path, monkeypatch):
    kind = "direct-silverpalace"
    values = {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game")}
    backend = backends.get(kind)(make_context(tmp_path, kind, values))
    (backend.prefix() / "drive_c").mkdir(parents=True)
    backend.install_dir().mkdir()
    (backend.install_dir() / sp.GAME_EXE).write_bytes(b"patched")
    backend._write_version_file(OLD, backend.game_tag)
    monkeypatch.setattr(backend, "_launcher_running", lambda: False)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda: False)
    monkeypatch.setattr(winegame, "scan_pids", lambda *_: [])
    monkeypatch.setattr(winegame.graphics, "vulkan_note", lambda: "")
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    return backend


def _launcher(game, version=NEW):
    path = game.install_dir().joinpath(*sp.GAME_CONF)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sp.game_conf_text(version, "D:\\", "2026-12-12"))
    return path


def _patch(game, version):
    path = game.install_dir() / sp.GAME_VERSION_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(version)


def _offer(game, monkeypatch, version, content=b"old"):
    file = directdl.RemoteFile(
        sp.GAME_EXE,
        "https://example.invalid/game",
        len(content),
        md5=hashlib.md5(content).hexdigest(),
    )
    plan = directdl.Plan(game.game_tag, version, files=(file,), exe=sp.GAME_EXE)
    monkeypatch.setattr(type(game), "plan_factory", staticmethod(lambda *_a, **_kw: plan))


@pytest.mark.parametrize("quick", [False, True])
@pytest.mark.parametrize("source", ["launcher", "hotfix", "record", "bad_conf"])
def test_older_list_skips_comparison(game, monkeypatch, quick, source):
    if source in ("record", "bad_conf"):
        game._write_version_file(NEW, game.game_tag)
        if source == "bad_conf":
            _launcher(game).write_bytes(b"unreadable")
    else:
        _launcher(game, NEW + "-hotfix" if source == "hotfix" else NEW)
    if source != "hotfix":
        _patch(game, NEW if source == "launcher" else OLD)
    _offer(game, monkeypatch, OLD)
    monkeypatch.setattr(directdl, "plan_missing", lambda *_a, **_k: pytest.fail("compared"))
    result = VerifyResult.from_report(game.verify(quick=quick))
    assert result.outcome == "nothing_to_verify"
    assert result.details["quick"] is quick
    assert "files" not in result.details["checks"]
    assert result.details["failed"] == []
    assert result.message == (
        f"Nadare's file list ({OLD}) is older than the installed game ({NEW}). "
        "Files cannot be checked yet. Wait for the list to catch up or update Nadare."
    )


def test_check_refreshes_page_actions_when_the_list_catches_up(game, monkeypatch):
    _launcher(game)
    _offer(game, monkeypatch, OLD)
    game.verify()
    stale = gamefacts.CommonStatus.from_status(game.status())
    assert not stale.can_repair and not stale.can_update
    assert stale.can_quick_check and stale.primary_operation() == "launch"
    _offer(game, monkeypatch, NEW, b"patched")
    assert VerifyResult.from_report(game.verify()).outcome == "passed"
    current = gamefacts.CommonStatus.from_status(game.status())
    assert current.can_repair and current.can_update
    assert current.primary_operation() == "launch"
    (game.install_dir() / sp.GAME_EXE).write_bytes(b"damaged")
    assert VerifyResult.from_report(game.verify()).outcome == "failed"


@pytest.mark.parametrize("source", ["hotfix", "before_adoption", "after_adoption"])
def test_status_tracks_the_real_list_and_launcher(game, source):
    _launcher(game, NEXT + "-hotfix" if source == "hotfix" else NEXT)
    game._write_latest(NEW)
    if source == "after_adoption":
        assert game._adopt_launcher_version(own_operation=True) == NEXT
    status = game.status()
    assert status.version == NEXT
    assert not gamefacts.update_available(status)
    assert "latest_version" not in status.data
    assert not status.data["can_repair"] and not status.data["can_update"]
    assert NEW in status.message and NEXT in status.message
    game._write_latest("1.0.10.0")
    newer = gamefacts.CommonStatus.from_status(game.status())
    assert newer.primary_operation() == "update"
    assert newer.can_update and newer.can_repair
    assert newer.latest_version == "1.0.10.0"


def test_interrupted_update_keeps_marker_without_refused_instructions(game, monkeypatch):
    _launcher(game, NEXT)
    game._write_install_marker((OLD, NEW))
    game._write_latest(NEW)
    _offer(game, monkeypatch, NEW)
    result = VerifyResult.from_report(game.verify())
    assert result.outcome == "nothing_to_verify"
    assert NEW in result.message and NEXT in result.message
    status = game.status()
    assert status.data["incomplete"] and status.data["update_interrupted"]
    assert "click" not in status.message.lower()
    assert "older" in status.message
    assert game._interrupted_update() == (OLD, NEW)
    _offer(game, monkeypatch, NEXT)
    current = VerifyResult.from_report(game.verify())
    assert current.outcome == "nothing_to_verify"
    assert "Resume" in current.message
    assert "RESUME" in game.status().message
    assert game._install_incomplete()


@pytest.mark.parametrize("action", ["update", "repair", "install"])
def test_suffixed_older_list_cannot_replace_the_game(game, monkeypatch, action):
    _launcher(game, NEW + "-hotfix")
    _offer(game, monkeypatch, OLD + "-hotfix")
    monkeypatch.setattr(directdl, "sync", lambda *_a, **_kw: pytest.fail("downgrade"))
    monkeypatch.setattr(game, "_ensure_default_runner", lambda **_kw: None)
    monkeypatch.setattr(game, "_ensure_direct_prefix", lambda: None)
    with pytest.raises(BackendError, match="1.0.1.0"):
        getattr(game, action)()
    assert not game._install_incomplete()


def test_pack_patch_still_checks_other_files_after_a_stale_list(game, monkeypatch):
    _launcher(game)
    _patch(game, "1.0.1.17")
    _offer(game, monkeypatch, OLD)
    assert VerifyResult.from_report(game.verify()).outcome == "nothing_to_verify"
    _offer(game, monkeypatch, NEW)
    assert game.verify()["failed"] == ["files"]


def test_page_explains_disabled_actions_and_restores_resume(game):
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    from nadare.gui.game_view import GameView

    app = widgets.QApplication.instance() or widgets.QApplication([])
    view = GameView()
    try:
        view.set_profile("sp", {"backend": "direct-silverpalace", "title": "Silver Palace"})
        _launcher(game)
        game._write_latest(OLD)
        view.set_status(game.status())
        assert view.verify.isEnabled() and view.quick_check_btn.isEnabled()
        for button in (view.update_btn, view.repair_btn):
            assert not button.isEnabled()
            assert "older" in button.toolTip()
        game._write_install_marker((OLD, NEW))
        view.set_status(game.status())
        assert view.primary.text() == "REFRESH"
        requests = []
        view.action_requested.connect(requests.append)
        view.primary.click()
        assert requests == ["verify"]
        game._write_latest(NEW)
        view.set_status(game.status())
        assert view.primary.text() == "RESUME" and view.primary.isEnabled()
    finally:
        view.deleteLater()
        app.processEvents()


def test_cli_skipped_check_is_nonzero_without_install_advice(game, monkeypatch):
    from argparse import Namespace

    from nadare import app
    from nadare.core import process

    _launcher(game)
    _offer(game, monkeypatch, OLD)
    monkeypatch.setattr(app, "create_backend", lambda *_a, **_kw: game)
    monkeypatch.setattr(process, "operation_in_progress", lambda _name: False)
    events = []
    args = Namespace(command="verify", quick=True)
    assert (
        app._run_backend_command(args, game.ctx.config, "sp", game.ctx.cancel, events.append) == 1
    )
    assert events[-1].data["outcome"] == "nothing_to_verify"
    assert "older" in events[-1].message
    assert "nadare install" not in events[-1].message


def test_refused_repair_refreshes_actions_until_a_real_update(game, monkeypatch):
    _launcher(game)
    game._write_latest(NEW)
    _offer(game, monkeypatch, OLD)
    synced = []
    monkeypatch.setattr(
        directdl, "sync", lambda plan, *_a, **_kw: synced.append(plan.version) or {}
    )
    with pytest.raises(BackendError, match="older"):
        game.repair()
    assert not synced
    assert not game.status().data["can_repair"]
    _offer(game, monkeypatch, NEXT, b"patched")
    game._write_latest(NEXT)
    assert gamefacts.primary_operation(game.status()) == "update"
    game.update()
    assert synced == [NEXT]
    assert game.status().version == NEXT
    assert not game._install_incomplete()
