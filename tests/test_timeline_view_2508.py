# SPDX-License-Identifier: GPL-3.0-or-later
"""#2508: per-game timeline tree in LogsDialog and Copy/Open timeline on GameView OUTPUT."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QTreeWidget

from nadare.core import paths, runlog
from nadare.gui.game_view import GameView
from nadare.gui.logs_dialog import LogsDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_sample_logs(tmp_path: Path):
    logs = tmp_path / "logs"
    prefix = tmp_path / "prefix"
    install = tmp_path / "install"
    now = datetime.now(UTC)
    t_old = now - timedelta(days=2)
    t_fail = now - timedelta(minutes=10)
    t_live = now - timedelta(minutes=1)

    # Older OK launch (should start collapsed).
    with runlog.RunLog("nte", "launch", logs_dir=logs, now=t_old, run_id="111111") as rl_old:
        rl_old.write_line("[step] Old launch step")
        rl_old.finish(outcome="ok", exit_code=0)

    # Failed launch with attached Unity Player.log.
    with runlog.RunLog("nte", "launch", logs_dir=logs, now=t_fail, run_id="222222") as rl_fail:
        rl_fail.write_line("[step] Starting Wine")
        rl_fail.write_line("[log] info:  DXVK: v2.7")
        rl_fail.write_line("error: Unhandled page fault in UnityPlayer.dll")
        rl_fail.finish(outcome="failed", exit_code=139, signal_name="SIGSEGV")

    player_log = (
        prefix
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "Studio"
        / "NTE"
        / "Player.log"
    )
    player_log.parent.mkdir(parents=True, exist_ok=True)
    home = os.path.expanduser("~")
    player_log.write_text(f"Unity crash at {home}/save uid=99887766\n", encoding="utf-8")
    ts_fail = (t_fail + timedelta(seconds=5)).timestamp()
    os.utime(player_log, (ts_fail, ts_fail))

    # Live running update (flock held).
    live = runlog.RunLog("nte", "update", logs_dir=logs, now=t_live, run_id="333333")
    live.open()
    live.write_line("[step] Syncing 1.5.12 directly")
    live.write_line("[progress] download: 1 MiB / 47 GiB")
    live.write_line("[progress] download: 4.2 GiB / 47 GiB")

    return logs, {"nte": (install, prefix)}, live


def test_timeline_tree_expand_collapse_summary_detailed_and_filters(qapp, tmp_path: Path) -> None:
    logs, folders, live = _make_sample_logs(tmp_path)
    try:
        dlg = LogsDialog(["nte"], profile="nte", directory=logs, follow=False, game_folders=folders)
        try:
            assert isinstance(dlg.tree, QTreeWidget)
            assert dlg.tree.wordWrap() is True
            assert dlg.tree.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            assert not hasattr(dlg, "latest_only")

            # 3 top-level runs: live update, failed launch, old ok launch.
            assert dlg.tree.topLevelItemCount() == 3
            # Latest run (0) and latest failed run (1) start expanded; old OK run (2) collapsed.
            assert dlg.tree.topLevelItem(0).isExpanded() is True
            assert dlg.tree.topLevelItem(1).isExpanded() is True
            assert dlg.tree.topLevelItem(2).isExpanded() is False

            # Summary is default: progress ticks & DXVK info are hidden.
            assert dlg.mode_summary_btn.isChecked() is True
            text_summary = dlg.current_text()
            assert "Syncing 1.5.12 directly" in text_summary
            assert "DXVK: v2.7" not in text_summary
            assert "4.2 GiB / 47 GiB" not in text_summary

            # Detailed mode reveals progress & DXVK info + verbose checkbox.
            dlg.mode_detailed_btn.click()
            assert dlg.mode_detailed_btn.isChecked() is True
            assert not dlg.verbose_box.isHidden()
            text_detail = dlg.current_text()
            assert "DXVK: v2.7" in text_detail or "DXVK/Wine info" in text_detail

            # Toggling verbose sets nadare logger to DEBUG and back to INFO.
            nadare_root = logging.getLogger("nadare")
            old_level = nadare_root.level
            try:
                dlg.verbose_box.setChecked(True)
                assert nadare_root.level == logging.DEBUG
                dlg.verbose_box.setChecked(False)
                assert nadare_root.level == logging.INFO
            finally:
                nadare_root.setLevel(old_level)

            # Source filter: turning off Wine/DXVK hides wine crash & DXVK lines.
            dlg.source_chips["wine"].setChecked(False)
            assert "DXVK: v2.7" not in dlg.current_text()
            dlg.source_chips["wine"].setChecked(True)

            # Level filter: keeping only Errors hides step lines.
            dlg.level_chips["info"].setChecked(False)
            dlg.level_chips["warn"].setChecked(False)
            assert "Syncing 1.5.12 directly" not in dlg.current_text()
            assert "UnityPlayer.dll" in dlg.current_text()
        finally:
            dlg.close()
    finally:
        live.close()


def test_jump_to_error_auto_expands_and_attachment_lazy_loads_redacted(
    qapp, tmp_path: Path
) -> None:
    logs, folders, live = _make_sample_logs(tmp_path)
    try:
        dlg = LogsDialog(["nte"], profile="nte", directory=logs, follow=False, game_folders=folders)
        try:
            # Collapse the failed run first, then Jump to error must expand & select the error.
            failed_run_item = dlg.tree.topLevelItem(1)
            failed_run_item.setExpanded(False)
            assert dlg.jump_error_btn.isEnabled()
            dlg.jump_error_btn.click()
            assert failed_run_item.isExpanded() is True
            cur = dlg.tree.currentItem()
            assert cur is not None and "UnityPlayer.dll" in cur.text(0)

            # Find Player.log attachment node under failed run and expand it (lazy load).
            att_item = None
            for i in range(failed_run_item.childCount()):
                ch = failed_run_item.child(i)
                if "Player.log" in ch.text(0):
                    att_item = ch
                    break
            assert att_item is not None
            att_item.setExpanded(True)
            assert att_item.childCount() >= 1
            body = att_item.child(0).text(0)
            assert "Unity crash" in body
            assert os.path.expanduser("~") not in body
            assert "99887766" not in body
        finally:
            dlg.close()
    finally:
        live.close()


def test_live_append_keeps_expanded_state_and_copy_selection(qapp, tmp_path: Path) -> None:
    logs, folders, live = _make_sample_logs(tmp_path)
    try:
        dlg = LogsDialog(["nte"], profile="nte", directory=logs, follow=False, game_folders=folders)
        try:
            # User collapses run 1 and expands run 2.
            dlg.tree.topLevelItem(1).setExpanded(False)
            dlg.tree.topLevelItem(2).setExpanded(True)

            # Live run writes a new step; _tick() updates live run without clobbering tree state.
            live.write_line("[step] Extracting game archive")
            dlg._tick()

            assert dlg.tree.topLevelItem(0).isExpanded() is True
            assert dlg.tree.topLevelItem(1).isExpanded() is False
            assert dlg.tree.topLevelItem(2).isExpanded() is True
            assert "Extracting game archive" in dlg.current_text()

            # Selecting a single event and clicking Copy copies that selection with Copied flash.
            run0 = dlg.tree.topLevelItem(0)
            target_child = next(
                run0.child(i)
                for i in range(run0.childCount())
                if "Extracting game archive" in run0.child(i).text(0)
            )
            dlg.tree.setCurrentItem(target_child)
            dlg.copy.click()
            assert "Extracting game archive" in QApplication.clipboard().text()
            assert dlg.copy.text() == "Copied"
        finally:
            dlg.close()
    finally:
        live.close()


def test_game_view_output_panel_has_copy_and_open_timeline(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    home = os.path.expanduser("~")

    view = GameView()
    try:
        view.set_profile("nte", {"title": "Neverness to Everness", "backend": "direct-nte"})
        view.console.setPlainText(f"Checking {home}/Games/NTE\n")
        assert hasattr(view, "console_copy")
        assert hasattr(view, "console_timeline")

        view.console_copy.click()
        clip = QApplication.clipboard().text()
        assert "Checking" in clip
        assert home not in clip
        assert view.console_copy.text() == "Copied"

        view.console_timeline.click()
        assert getattr(view, "_logs_dialog", None) is not None
        assert isinstance(view._logs_dialog.tree, QTreeWidget)
        view._logs_dialog.close()
    finally:
        view.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize(
    ("env", "shown", "hidden"),
    [
        ({"NADARE_FLATPAK": "1"}, "Flatpak", "source"),
        ({"APPIMAGE": "/tmp/Nadare.AppImage"}, "AppImage", "source"),
        ({}, None, "source"),
    ],
)
def test_run_header_names_the_package_but_not_a_source_checkout(
    monkeypatch, tmp_path: Path, env, shown, hidden
) -> None:
    """A run from a code checkout says nothing about packaging in its header (#2508)."""
    from nadare.core import timeline
    from nadare.gui.logs_dialog import _format_run_header

    for name in ("NADARE_FLATPAK", "APPIMAGE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    real_exists = runlog.Path.exists
    monkeypatch.setattr(
        runlog.Path, "exists", lambda p: str(p) != "/.flatpak-info" and real_exists(p)
    )
    with runlog.RunLog("nte", "update", logs_dir=tmp_path) as rl:
        rl.write_line("[step] syncing")
        rl.finish(outcome="ok", exit_code=0)
        path = rl.path
    (run,) = timeline.parse_run_file(path, profile="nte")
    header = _format_run_header(run, show_profile=False)
    assert hidden not in header
    if shown:
        assert f"· {shown}" in header
