# SPDX-License-Identifier: GPL-3.0-or-later
"""#2505: Nadare's own log lines mirror into the active run log and carry run/game tags."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest

from nadare.core import logging as nadare_logging
from nadare.core import runlog


@pytest.fixture
def isolated_app_log(tmp_path: Path):
    app_log = tmp_path / "logs" / "nadare.log"
    nadare_logging.reset()
    nadare_logging.setup(level=logging.INFO, filename=app_log)
    try:
        yield app_log, tmp_path / "logs"
    finally:
        nadare_logging.reset()


def test_lastdiff_skips_appear_in_update_log_and_tagged_in_nadare_log(
    isolated_app_log: tuple[Path, Path],
) -> None:
    app_log, logs_dir = isolated_app_log
    lastdiff_log = logging.getLogger("nadare.core.lastdiff")

    with runlog.RunLog("nte", "update", logs_dir=logs_dir) as rl:
        lastdiff_log.info(
            "object patch %s skipped: %s",
            "pakchunk0-Windows_0_P.ucas",
            "the installed file is not the version this patch was made for",
        )
        rl.finish(outcome="ok", exit_code=0)
        run_path = rl.path
        run_id = rl.run_id

    assert run_path is not None
    run_text = run_path.read_text(encoding="utf-8")
    assert "[info/lastdiff] object patch pakchunk0-Windows_0_P.ucas skipped:" in run_text

    app_text = app_log.read_text(encoding="utf-8")
    assert f"[nte/update#{run_id}]" in app_text
    assert "pakchunk0-Windows_0_P.ucas skipped:" in app_text


def test_two_concurrent_runs_do_not_cross(isolated_app_log: tuple[Path, Path]) -> None:
    app_log, logs_dir = isolated_app_log
    barrier = threading.Barrier(2)
    paths: dict[str, Path] = {}
    ids: dict[str, str] = {}

    def worker(game: str, op: str, marker: str) -> None:
        log = logging.getLogger("nadare.core.directdl")
        with runlog.RunLog(game, op, logs_dir=logs_dir) as rl:
            barrier.wait(timeout=5)
            log.info("fallback event %s", marker)
            barrier.wait(timeout=5)
            rl.finish(outcome="ok", exit_code=0)
            assert rl.path is not None
            paths[game] = rl.path
            ids[game] = rl.run_id

    t1 = threading.Thread(target=worker, args=("nte", "update", "MARKER_NTE_ONLY"))
    t2 = threading.Thread(target=worker, args=("wuwa", "install", "MARKER_WUWA_ONLY"))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    nte_text = paths["nte"].read_text(encoding="utf-8")
    wuwa_text = paths["wuwa"].read_text(encoding="utf-8")
    assert "MARKER_NTE_ONLY" in nte_text
    assert "MARKER_WUWA_ONLY" not in nte_text
    assert "MARKER_WUWA_ONLY" in wuwa_text
    assert "MARKER_NTE_ONLY" not in wuwa_text

    app_text = app_log.read_text(encoding="utf-8")
    assert f"[nte/update#{ids['nte']}] fallback event MARKER_NTE_ONLY" in app_text
    assert f"[wuwa/install#{ids['wuwa']}] fallback event MARKER_WUWA_ONLY" in app_text


def test_worker_threads_and_pool_inherit_run_context(
    isolated_app_log: tuple[Path, Path],
) -> None:
    app_log, logs_dir = isolated_app_log
    log = logging.getLogger("nadare.core.kuropatch")

    with runlog.RunLog("wuwa", "update", logs_dir=logs_dir) as rl:

        def from_pool(idx: int) -> None:
            log.info("patch chunk_%d skipped: checksum mismatch", idx)

        def from_thread() -> None:
            log.warning("helper thread warning")

        with runlog.ContextThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(from_pool, i) for i in range(2)]
            for fut in futs:
                fut.result(timeout=5)

        t = runlog.spawn_thread(from_thread, name="test-helper")
        t.start()
        t.join(timeout=5)
        rl.finish(outcome="ok", exit_code=0)
        run_path = rl.path
        run_id = rl.run_id

    assert run_path is not None
    run_text = run_path.read_text(encoding="utf-8")
    assert "patch chunk_0 skipped: checksum mismatch" in run_text
    assert "patch chunk_1 skipped: checksum mismatch" in run_text
    assert "[warn/kuropatch] helper thread warning" in run_text

    app_text = app_log.read_text(encoding="utf-8")
    assert f"[wuwa/update#{run_id}] patch chunk_0 skipped:" in app_text
    assert f"[wuwa/update#{run_id}] helper thread warning" in app_text


def test_out_of_run_game_line_carries_game_id_tag(
    isolated_app_log: tuple[Path, Path],
) -> None:
    app_log, _logs_dir = isolated_app_log
    log = logging.getLogger("nadare.launchnotice")
    log.info("shortcut launch refused", extra={"profile": "Blue Archive"})
    app_text = app_log.read_text(encoding="utf-8")
    gid = runlog.game_id("Blue Archive")
    assert f"[{gid}] shortcut launch refused" in app_text


def test_debug_lines_only_mirrored_when_verbose(
    isolated_app_log: tuple[Path, Path],
) -> None:
    _app_log, logs_dir = isolated_app_log
    log = logging.getLogger("nadare.core.directdl")
    old_child = log.level
    log.setLevel(logging.DEBUG)  # child emits DEBUG while root logger stays INFO
    try:
        with runlog.RunLog("nte", "update", logs_dir=logs_dir) as rl:
            log.debug("hidden debug line")
            log.info("visible info line")
            rl.finish(outcome="ok", exit_code=0)
            p1 = rl.path

        assert p1 is not None
        t1 = p1.read_text(encoding="utf-8")
        assert "hidden debug line" not in t1
        assert "visible info line" in t1

        nadare_logging.setup(level=logging.DEBUG)
        with runlog.RunLog("nte", "update", logs_dir=logs_dir) as rl2:
            log.debug("verbose debug line")
            rl2.finish(outcome="ok", exit_code=0)
            p2 = rl2.path

        assert p2 is not None
        assert "verbose debug line" in p2.read_text(encoding="utf-8")
    finally:
        log.setLevel(old_child)


def test_worker_binds_its_run_even_when_the_first_event_comes_from_a_helper_thread(
    isolated_app_log: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is bound on the worker thread before the backend starts (#2505).

    The log used to open on the first line written; when that line came from a download or
    output-reader thread, the run was bound there and the worker thread's own log lines were
    never mirrored into the run log.
    """
    from nadare.core.config import Config
    from nadare.core.events import Event
    from nadare.gui import workers

    _app_log, logs_dir = isolated_app_log

    class _Backend:
        def __init__(self, emit):
            self._emit = emit

        def update(self):
            first = Event("log", "first, from a helper")
            helper = threading.Thread(target=self._emit, args=(first,))
            helper.start()
            helper.join()
            logging.getLogger("nadare.core.directdl").info("said on the worker thread")
            return 0

    monkeypatch.setattr(workers.paths, "logs_dir", lambda: logs_dir)
    monkeypatch.setattr(workers, "create", lambda *a, emit, **k: _Backend(emit))
    worker = workers.BackendWorker(Config.load(logs_dir.parent / "config.json"), "nte", "update")
    worker.run()

    (path,) = (logs_dir / "nte").glob("update-*.log")
    text = path.read_text(encoding="utf-8")
    assert "first, from a helper" in text
    assert "said on the worker thread" in text
    assert runlog.current_run() is None
