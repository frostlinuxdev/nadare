# SPDX-License-Identifier: GPL-3.0-or-later
"""#2281 item 4: Check game files on a direct game shows byte progress and can be cancelled."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import direct
from nadare.core import backends
from nadare.core import directdl as dd
from nadare.core.events import Cancelled, Event


def _plan(sizes: list[int]) -> dd.Plan:
    files = tuple(
        dd.RemoteFile(path=f"data/f{i}.bin", url=f"https://cdn.example/f{i}.bin", size=size)
        for i, size in enumerate(sizes)
    )
    return dd.Plan(game_tag="t", version="1", files=files, exe="game.exe")


def _write(root, plan: dd.Plan) -> None:
    for rf in plan.files:
        path = root / rf.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * rf.size)


def test_plan_missing_reports_checked_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "_CHECK_PROGRESS_INTERVAL", 0.0)
    plan = _plan([10, 1000, 5, 85])
    _write(tmp_path, plan)
    seen: list[tuple[int, int]] = []
    dd.plan_missing(plan, tmp_path, verify=False, byte_progress=lambda a, b: seen.append((a, b)))
    assert seen[-1] == (1100, 1100)
    assert all(total == 1100 for _done, total in seen)
    assert [done for done, _ in seen] == sorted(done for done, _ in seen)


@pytest.fixture
def wuwa(tmp_path):
    ctx = make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    events: list[Event] = []
    ctx.emit = events.append
    backend = direct.WutheringWavesBackend(ctx)
    backend.install_dir = lambda: tmp_path / "game"
    plan = _plan([100, 300])
    backend.plan = lambda: plan
    _write(tmp_path / "game", plan)
    return backend, events


def test_direct_verify_emits_byte_progress(wuwa, monkeypatch):
    monkeypatch.setattr(dd, "_CHECK_PROGRESS_INTERVAL", 0.0)
    backend, events = wuwa
    assert backend._missing_entries(verify=False) == []
    progress = [e for e in events if e.kind == "progress"]
    assert progress, [e.message for e in events]
    last = progress[-1]
    assert last.progress == 1.0
    assert last.data["stage"] == "verify"
    assert (last.data["done"], last.data["total"]) == (400, 400)


def test_direct_verify_stops_on_cancel(wuwa):
    backend, _events = wuwa
    backend.ctx.cancel.cancel()
    with pytest.raises(Cancelled):
        backend._missing_entries()


def test_only_direct_games_offer_cancel_while_checking_files():
    assert backends.verify_cancellable("direct-wuwa")
    assert not backends.verify_cancellable("steam")
    assert not backends.verify_cancellable("no-such-kind")


def test_direct_verify_skips_a_list_the_sync_would_refuse(wuwa):
    backend, events = wuwa
    (backend.prefix() / "drive_c").mkdir(parents=True, exist_ok=True)
    backend.direct_target = lambda: backend.install_dir() / "data/f0.bin"
    backend._write_version_file("2", backend.game_tag)
    result = backend.verify()
    assert result.get("outcome") == "nothing_to_verify"
    assert "older" in result["message"]
    assert not [e for e in events if e.kind == "progress"]
