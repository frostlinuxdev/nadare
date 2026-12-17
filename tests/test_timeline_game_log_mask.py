# SPDX-License-Identifier: GPL-3.0-or-later
"""A timeline shared with game logs masks them the way the Logs window does (#2507, #2157).

Game log excerpts carry account ids and names that the plain app-log redaction does not
know about, and a log's file name can hold the account id too.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from nadare.core import timeline

UID = "918273645"


def _timeline(log: Path) -> timeline.GameTimeline:
    now = datetime.now(UTC)
    ev = timeline.TimelineEvent(
        ts=now,
        dt_ms=None,
        seq=0,
        game="g",
        run_id="abc123",
        op="launch",
        source=f"game:{log.name}",
        level="info",
        kind="attachment",
        msg=f"{log.name} (100 B)",
        raw=str(log),
        attachment=log,
        attachment_size=100,
    )
    run = timeline.TimelineRun(
        profile="g",
        game_id="g",
        op="launch",
        run_id="abc123",
        path=None,
        status="failed",
        started=now,
        ended=None,
        duration_secs=1.0,
        build="x",
        pid=None,
        note="",
        failure_reason="",
        error_count=1,
        events=(),
        attachments=(ev,),
    )
    return timeline.GameTimeline(profile="g", runs=(run,), orphan_events=())


def test_shared_game_log_excerpt_and_name_are_masked(tmp_path: Path) -> None:
    log = tmp_path / f"Player-uid_{UID}.log"
    log.write_text(f"uid={UID} userName=SomePlayer\nloaded level 3\n")
    out = timeline.render_timeline_text(_timeline(log), redact=True, include_game_logs=True)
    assert UID not in out
    assert "SomePlayer" not in out
    assert "loaded level 3" in out


def test_an_unredacted_timeline_keeps_the_game_log_as_is(tmp_path: Path) -> None:
    log = tmp_path / f"Player-uid_{UID}.log"
    log.write_text(f"uid={UID}\n")
    out = timeline.render_timeline_text(_timeline(log), redact=False, include_game_logs=True)
    assert UID in out
