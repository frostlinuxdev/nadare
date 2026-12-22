# SPDX-License-Identifier: GPL-3.0-or-later
"""A quick check (sizes only) next to the full hash check (#1951).

Check hashes every file; on a 100 GB install that takes minutes. The quick check compares
sizes only. Its result says the sizes match, never that the files were verified.
"""

from __future__ import annotations

import pytest
from test_direct_backend import game  # noqa: F401 (fixture)
from test_repair import _cli_config, qapp  # noqa: F401 (fixture)

from nadare.core.backends import Status


def _same_size_damage(game) -> None:  # noqa: F811
    path = game.install_dir() / "extra/l.bin"
    path.write_bytes(b"X" * path.stat().st_size)


# ---- backend ------------------------------------------------------------------------------


def test_a_quick_check_passes_on_matching_sizes_and_says_so(game):  # noqa: F811
    game.install()
    result = game.verify(quick=True)
    assert result["verified"] is True
    assert result["quick"] is True
    assert "sizes match" in result["message"]
    assert "all checks passed" not in result["message"]


def test_a_quick_check_does_not_hash(game):  # noqa: F811
    game.install()
    _same_size_damage(game)
    assert game.verify(quick=True)["verified"] is True
    full = game.verify()
    assert full["verified"] is False
    assert "quick" not in full or full["quick"] is False


def test_a_quick_check_finds_a_missing_file(game):  # noqa: F811
    game.install()
    (game.install_dir() / "extra/l.bin").unlink()
    result = game.verify(quick=True)
    assert result["verified"] is False
    assert "extra/l.bin" in result["message"]


def test_a_quick_check_finds_a_file_of_the_wrong_size(game):  # noqa: F811
    game.install()
    (game.install_dir() / "extra/l.bin").write_bytes(b"short")
    assert game.verify(quick=True)["verified"] is False


def test_status_offers_the_quick_check_only_when_installed(game):  # noqa: F811
    assert not game.status().data.get("can_quick_check")
    game.install()
    assert game.status().data["can_quick_check"] is True


# ---- CLI ----------------------------------------------------------------------------------


def test_the_cli_quick_flag_reaches_the_backend(tmp_path, monkeypatch, capsys):
    from nadare import app

    _config, path = _cli_config(tmp_path)
    calls: list = []

    class Fake:
        quick_check = True

        def requires_notice_ack(self) -> bool:
            return False

        def verify(self, quick: bool = False) -> dict:
            calls.append(quick)
            return {"verified": True, "message": "sizes match", "checks": {}, "quick": quick}

    monkeypatch.setattr(app, "create_backend", lambda *a, **k: Fake())
    assert app.run_cli(["-c", str(path), "verify", "-p", "game", "--quick"]) == 0
    assert calls == [True]
    assert app.run_cli(["-c", str(path), "verify", "-p", "game"]) == 0
    assert calls == [True, False]


def test_the_cli_quick_flag_is_refused_where_there_is_no_quick_check(tmp_path, monkeypatch, capsys):
    from nadare import app

    _config, path = _cli_config(tmp_path)

    class Fake:
        def requires_notice_ack(self) -> bool:
            return False

        def verify(self) -> dict:
            pytest.fail("must not run a full check when a quick one was asked for")

    monkeypatch.setattr(app, "create_backend", lambda *a, **k: Fake())
    assert app.run_cli(["-c", str(path), "verify", "-p", "game", "--quick"]) != 0
    assert "quick check" in capsys.readouterr().err.lower()


# ---- GUI ----------------------------------------------------------------------------------


def test_the_worker_runs_a_quick_check(tmp_path, monkeypatch):
    from nadare.core.config import Config
    from nadare.gui import workers

    assert "verify_quick" in workers.OPERATIONS
    assert "verify_quick" not in workers.MUTATING
    calls: list = []

    class Fake:
        def verify(self, quick: bool = False) -> dict:
            calls.append(quick)
            return {"verified": True, "message": "sizes match", "checks": {}, "quick": True}

    monkeypatch.setattr(workers, "create", lambda *a, **k: Fake())
    workers.BackendWorker(Config.load(tmp_path / "config.json"), "p", "verify_quick").run()
    assert calls == [True]


def test_the_quick_check_has_the_same_policy_as_check():
    from nadare.core import operation_policy as op

    assert op.policy_for("verify_quick") == op.policy_for("verify")


def test_the_quick_check_button_needs_can_quick_check_and_an_idle_page(qapp):  # noqa: F811
    from nadare.gui.game_view import GameView

    view = GameView()
    emitted: list[str] = []
    view.action_requested.connect(emitted.append)
    view.set_profile("g", {"backend": "direct-bd2", "title": "G"})
    view.set_status(Status("installed", data={}))
    assert not view.quick_check_btn.isEnabled()
    assert not view.quick_check_btn.isVisible()

    view.set_status(Status("installed", data={"can_quick_check": True}))
    assert view.quick_check_btn.isEnabled()
    assert view.quick_check_btn.isVisible()
    assert "size" in view.quick_check_btn.toolTip()
    view.quick_check_btn.trigger()
    assert emitted == ["verify_quick"]

    view.set_busy("verify")
    assert not view.quick_check_btn.isEnabled()
    view.deleteLater()
