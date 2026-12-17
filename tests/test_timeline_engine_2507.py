# SPDX-License-Identifier: GPL-3.0-or-later
"""#2507: core/timeline.py — ordering, old formats, nadare.log merge, attachments, collapsing."""

from __future__ import annotations

import os
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nadare.core import runlog, timeline


def _write(path: Path, text: str, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_parses_v2_v1_legacy_flat_and_background_in_order(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    t1 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)

    # Legacy flat multi-session log (2 runs in one file).
    _write(
        logs / "nte-launch.log",
        """
        ===== 2026-12-10T10:00:00 launch (nte) | nadare 0.1.0b20 =====
        +   0.0s [step] First legacy launch
        +   5.0s [end] exit=0 after 5s
        ===== 2026-12-11T10:00:00 launch (nte) | nadare 0.1.0b20 =====
        +   0.0s [step] Second legacy launch
        +   2.0s [end] failed: boom after 2s
        """,
        t1.timestamp(),
    )
    # v1 per-game run log (no run_id/started/pid/build lines).
    _write(
        logs / "nte" / "update-20261212-100000.log",
        """
        ===== 2026-12-12T10:00:00 update (nte) | nadare 0.1.0b39 =====
        +   0.0s [step] v1 update step
        +  10.5s [end] exit=0 after 10s
        """,
        t2.timestamp(),
    )
    # v2 RunLog (UTC header + run_id + structured [end]).
    with runlog.RunLog("nte", "update", logs_dir=logs, now=t3, run_id="a1b2c3") as rl:
        rl.write_line("[step] v2 update step")
        rl.write_line("[info/lastdiff] object patch a.ucas skipped: wrong version")
        rl.finish(outcome="ok", exit_code=0)

    # Background rolling log.
    with runlog.RunLog("nte", "status", logs_dir=logs, rolling=True, now=t2) as bg:
        bg.write_line("[status] ok")
        bg.finish(outcome="ok", exit_code=0)

    tl = timeline.build_timeline(["nte"], logs, profile="nte")
    # 2 legacy + 1 v1 + 1 v2 + 1 background = 5 runs.
    assert len(tl.runs) == 5
    # Newest first: v2 update at t3 is first.
    assert tl.runs[0].run_id == "a1b2c3"
    assert tl.runs[0].op == "update"
    assert tl.runs[0].status == "ok"
    # Events inside v2 run are in monotonic seq order.
    seqs = [e.seq for e in tl.runs[0].events]
    assert seqs == sorted(seqs)
    # Legacy failed run is readable and marked failed.
    assert any(r.status == "failed" and "boom" in r.failure_reason for r in tl.runs)
    # Background run is present.
    assert any(r.op == "background" for r in tl.runs)


def test_nadare_log_attribution_dedups_in_run_and_keeps_out_of_run(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)
    with runlog.RunLog("nte", "update", logs_dir=logs, now=t0, run_id="abc123") as rl:
        rl.write_line("[info/lastdiff] already in run log")
        rl.finish(outcome="ok", exit_code=0)

    _write(
        logs / "nadare.log",
        (
            "2026-12-15T08:00:01.000Z INFO    nadare.core.lastdiff: "
            "[nte/update#abc123] already in run log\n"
            "2026-12-15T08:05:00.000Z WARNING nadare.launchnotice: "
            "[nte] shortcut refused: update needed\n"
            "2026-12-15T08:06:00.000Z WARNING nadare.launchnotice: [wuwa] other game line\n"
        ),
        t0.timestamp(),
    )

    tl = timeline.build_timeline(["nte", "wuwa"], logs, profile="nte")
    orphan_msgs = [e.msg for e in tl.orphan_events]
    assert any("shortcut refused: update needed" in m for m in orphan_msgs)
    assert not any("already in run log" in m for m in orphan_msgs)
    assert not any("other game line" in m for m in orphan_msgs)


def test_attaches_game_logs_czn_stub_and_system_blocks(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    prefix = tmp_path / "prefix"
    install = tmp_path / "install"
    t_launch = datetime.now(UTC) - timedelta(minutes=10)
    t_during = (t_launch + timedelta(seconds=15)).timestamp()
    t_orphan = (t_launch - timedelta(hours=3)).timestamp()

    with runlog.RunLog("nte", "launch", logs_dir=logs, now=t_launch, run_id="112233") as rl:
        rl.write_line("[step] Starting game")
        rl.finish(outcome="ok", exit_code=0)

    # Unity Player.log modified during the launch window -> attaches to launch run.
    player_log = _write(
        prefix
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "Studio"
        / "Game"
        / "Player.log",
        "Unity engine started\n",
        t_during,
    )
    # CZN stub log modified during launch window -> attaches to launch run.
    stub_log = _write(logs / "nte-czn-stub.log", "czn stub banner\n", t_during)
    # Older DXVK log outside launch window -> orphan block.
    orphan_log = _write(prefix / "old_d3d11.log", "dxvk old\n", t_orphan)
    # System logs -> orphan system blocks.
    _write(logs / "steam-runtime-system-info.log", "steamrt ok\n", t_during)
    _write(logs / "nadare-stacks.log", "Thread 0x1:\n", t_during)

    tl = timeline.build_timeline(
        ["nte"],
        logs,
        profile="nte",
        game_folders={"nte": (install, prefix)},
        include_system=True,
    )
    launch = next(r for r in tl.runs if r.run_id == "112233")
    attached_paths = {a.attachment for a in launch.attachments}
    assert player_log in attached_paths
    assert stub_log in attached_paths
    assert orphan_log not in attached_paths

    orphan_paths = {e.attachment for e in tl.orphan_events if e.attachment is not None}
    assert orphan_log in orphan_paths
    assert (logs / "steam-runtime-system-info.log") in orphan_paths
    assert (logs / "nadare-stacks.log") in orphan_paths


def test_collapse_events_folds_repeats_but_never_errors_or_crashes() -> None:
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)

    def ev(seq: int, source: str, level: str, kind: str, msg: str, wine_noise: bool = False):
        return timeline.TimelineEvent(
            ts=t0 + timedelta(seconds=seq),
            dt_ms=seq * 1000,
            seq=seq,
            game="nte",
            run_id="abcdef",
            op="update",
            source=source,
            level=level,
            kind=kind,
            msg=msg,
            raw=msg,
            is_wine_noise=wine_noise,
            template=timeline.normalize_template(source, kind, msg),
        )

    events_in = [
        ev(0, "nadare.lastdiff", "info", "log", "object patch a.ucas skipped: wrong version"),
        ev(1, "nadare.lastdiff", "info", "log", "object patch b.ucas skipped: wrong version"),
        ev(2, "nadare.lastdiff", "info", "log", "object patch c.ucas skipped: wrong version"),
        ev(3, "nadare", "info", "progress", "download: 1 MiB / 47 GiB"),
        ev(4, "nadare", "info", "progress", "download: 4 GiB / 47 GiB"),
        ev(5, "dxvk", "info", "log", "info:  DXVK: v2.7", wine_noise=True),
        ev(6, "dxvk", "info", "log", "info:  Found device: AMD", wine_noise=True),
        ev(7, "wine", "error", "log", "Unhandled page fault in UnityPlayer.dll"),
        ev(8, "wine", "error", "log", "Unhandled page fault in UnityPlayer.dll"),
        ev(9, "wine", "error", "log", "Unhandled page fault in UnityPlayer.dll"),
    ]
    collapsed = timeline.collapse_events(events_in)
    groups = [it for it in collapsed if isinstance(it, timeline.EventGroup)]
    assert len(groups) == 3  # skips, progress, dxvk info
    assert "3 patches skipped" in groups[0].summary
    assert "4 GiB / 47 GiB" in groups[1].summary
    # All 3 crash/error lines remain individual TimelineEvents!
    err_items = [
        it for it in collapsed if isinstance(it, timeline.TimelineEvent) and it.level == "error"
    ]
    assert len(err_items) == 3


def test_filter_summary_vs_detailed_and_render_timeline_txt(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    home = os.path.expanduser("~")
    t_live = datetime(2026, 12, 15, 8, 41, 40, tzinfo=UTC)

    rl_live = runlog.RunLog("nte", "update", logs_dir=logs, now=t_live, run_id="feed01")
    rl_live.open()
    try:
        rl_live.write_line("[step] Syncing 1.5.12")
        rl_live.write_line(f"[log] folder: {home}/Games/NTE")
        rl_live.write_line("[progress] download: 1 MiB / 47 GiB")
        rl_live.write_line("[log] info:  DXVK: v2.7")
        rl_live.write_line("error: Out of disk space")

        tl = timeline.build_timeline(["nte"], logs, profile="nte")
        live_run = tl.runs[0]
        assert live_run.status == "running"

        summary_evs = timeline.filter_timeline_events(live_run.events, mode="summary")
        assert any("Syncing 1.5.12" in e.msg for e in summary_evs)
        assert any("Out of disk space" in e.msg for e in summary_evs)
        assert not any(e.kind == "progress" for e in summary_evs)
        assert not any("DXVK: v2.7" in e.msg for e in summary_evs)

        txt = timeline.render_timeline_text(tl, redact=True, detailed=True)
        assert "STILL RUNNING" in txt
        assert home not in txt
        assert "Syncing 1.5.12" in txt
        assert "Out of disk space" in txt
    finally:
        rl_live.close()

    # After close without finish -> INTERRUPTED footer in timeline.txt.
    tl_dead = timeline.build_timeline(["nte"], logs, profile="nte")
    txt_dead = timeline.render_timeline_text(tl_dead, redact=True, detailed=True)
    assert "INTERRUPTED" in txt_dead


def test_untagged_lines_are_nadare_in_runs_that_start_no_wine(tmp_path: Path) -> None:
    """An update's ``[log]`` lines are the backend's own, not Wine output (#2507)."""
    logs = tmp_path / "logs"
    update = _write(
        logs / "nte" / "update-20261215-084140.log",
        """
        ===== 2026-12-15T08:41:40 update (nte) | nadare 0.1.0b40 =====
        +   0.0s [log] Neverness to Everness: patched 0 of 9 changed file(s)
        +   0.7s [log] Download sync: workers requested=6, connections opened=0
        +   1.0s [end] exit=0 after 1s
        """,
    )
    launch = _write(
        logs / "nte" / "launch-20261215-090000.log",
        """
        ===== 2026-12-15T09:00:00 launch (nte) | nadare 0.1.0b40 =====
        +   1.0s [log] 0024:err:module:import_dll Library MSVCP140.dll not found
        +   2.0s [log] some plain game output
        +   3.0s [end] exit=0 after 3s
        """,
    )
    (up,) = timeline.parse_run_file(update, profile="nte")
    sources = {e.msg: e.source for e in up.events if e.kind == "log"}
    assert sources["Neverness to Everness: patched 0 of 9 changed file(s)"] == "nadare"
    assert sources["Download sync: workers requested=6, connections opened=0"] == "nadare"

    (la,) = timeline.parse_run_file(launch, profile="nte")
    launch_sources = {e.source for e in la.events if e.kind == "log"}
    assert launch_sources == {"wine"}
