# SPDX-License-Identifier: GPL-3.0-or-later
"""#2509: unified diagnostic bundle (.zip) with timeline, report, raw logs, and 8 MiB cap."""

from __future__ import annotations

import os
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QFileDialog

from nadare.core import logview, runlog
from nadare.gui.logs_dialog import LogsDialog
from nadare.gui.support_report import ReportDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _setup_fixture(tmp_path: Path):
    logs = tmp_path / "logs"
    logs.mkdir()
    home = os.path.expanduser("~")
    now = datetime.now(UTC)

    # Small nadare.log (< 32 KiB) + rotated nadare.log.1.
    (logs / "nadare.log").write_text(
        f"2026-12-15T08:00:00.000Z INFO    nadare.gui: started at {home}/nadare\n",
        encoding="utf-8",
    )
    (logs / "nadare.log.1").write_text(
        "2026-12-15T07:59:00.000Z WARNING nadare.core: rotated previous line\n",
        encoding="utf-8",
    )
    (logs / "steam-runtime-system-info.log").write_text("steamrt ok\n", encoding="utf-8")
    (logs / "nadare-stacks.log").write_text("Thread 0x1:\n", encoding="utf-8")

    # Target game "nte" run + game log.
    with runlog.RunLog("nte", "launch", logs_dir=logs, now=now - timedelta(minutes=2)) as rl:
        rl.write_line(f"[step] Launch {home}/Games/NTE")
        rl.write_line("contact player@example.com +49 151 2345 6789")
        rl.finish(outcome="ok", exit_code=0)

    nte_prefix = tmp_path / "nte_prefix"
    plog = nte_prefix / "drive_c/users/steamuser/AppData/LocalLow/Studio/NTE/Player.log"
    plog.parent.mkdir(parents=True)
    plog.write_text(f"Unity log at {home}/save uid=99887766\n", encoding="utf-8")

    # Another game "wuwa" run + game log -> MUST be excluded when profile="nte".
    with runlog.RunLog("wuwa", "launch", logs_dir=logs, now=now - timedelta(minutes=1)) as rl2:
        rl2.write_line("[step] Secret other game wuwa")
        rl2.finish(outcome="ok", exit_code=0)
    wuwa_prefix = tmp_path / "wuwa_prefix"
    wlog = wuwa_prefix / "drive_c/users/steamuser/AppData/LocalLow/Kuro/Wuwa/Player.log"
    wlog.parent.mkdir(parents=True)
    wlog.write_text("other game player log\n", encoding="utf-8")

    folders = {
        "nte": (tmp_path / "nte_install", nte_prefix),
        "wuwa": (tmp_path / "wuwa_install", wuwa_prefix),
    }
    return logs, folders


def test_diagnostic_bundle_layout_redaction_and_game_isolation(tmp_path: Path) -> None:
    logs, folders = _setup_fixture(tmp_path)
    home = os.path.expanduser("~")
    dest = tmp_path / "diag.zip"

    count = logview.diagnostic_bundle(
        ["nte", "wuwa"],
        logs,
        dest,
        profile="nte",
        redact=True,
        game_folders=folders,
        report_text=f"# Report\nHome: {home}/Games\n",
    )
    assert count >= 5
    assert (dest.stat().st_mode & 0o777) == 0o600

    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        assert {
            "README.txt",
            "report.txt",
            "timeline.txt",
            "raw/nadare.log",
            "raw/nadare.log.1",
            "raw/steam-runtime-system-info.log",
            "raw/nadare-stacks.log",
        } <= names
        assert any(n.startswith("raw/nte/launch-") for n in names)
        assert any(n.startswith("raw/nte/game/") and n.endswith("Player.log") for n in names)
        # Other game excluded!
        assert not any("wuwa" in n for n in names)

        for member in names:
            content = zf.read(member).decode("utf-8")
            assert home not in content, f"home leaked in {member}"
            assert "player@example.com" not in content, f"email leaked in {member}"
            assert "+49 151 2345 6789" not in content, f"phone leaked in {member}"
            assert "99887766" not in content, f"uid leaked in {member}"


def test_diagnostic_bundle_cap_drops_oldest_raw_runs_first(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "nadare.log").write_text("2026-12-15T08:00:00Z INFO nadare: ok\n", encoding="utf-8")

    # Write 3 runs with random incompressible payloads so compressed zip exceeds a tight cap.
    def _rand_blob(seed: int) -> str:
        import base64
        import hashlib

        chunks = []
        for i in range(400):
            h = hashlib.sha256(f"{seed}:{i}".encode()).digest()
            chunks.append(base64.b64encode(h).decode("ascii"))
        return "\n".join(chunks)

    base = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
    paths_made: list[Path] = []
    for idx in range(3):
        p = logs / "nte" / f"launch-2026121{idx}-100000.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        stamp_str = (base + timedelta(days=idx)).strftime("%Y-%m-%dT%H:%M:%S")
        p.write_text(
            f"===== {stamp_str} launch (nte) | nadare 0.1.0b41 =====\n"
            + _rand_blob(idx)
            + "\n+ 1.0s [end] outcome=ok exit=0 duration=1s after 1s\n",
            encoding="utf-8",
        )
        ts = (base + timedelta(days=idx)).timestamp()
        os.utime(p, (ts, ts))
        paths_made.append(p)

    dest_full = tmp_path / "full.zip"
    logview.diagnostic_bundle(
        ["nte"],
        logs,
        dest_full,
        profile="nte",
        redact=False,
        max_zip_bytes=8 * 1024 * 1024,
        report_text="# Report\nok\n",
    )
    full_size = dest_full.stat().st_size

    dest = tmp_path / "capped.zip"
    # Cap slightly below full_size so only the oldest run (idx=0) drops while idx=1 & idx=2 stay.
    logview.diagnostic_bundle(
        ["nte"],
        logs,
        dest,
        profile="nte",
        redact=False,
        max_zip_bytes=full_size - 4096,
        report_text="# Report\nok\n",
    )
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        # Never dropped: README, report, timeline, nadare.log, newest run (idx=2).
        assert {"README.txt", "report.txt", "timeline.txt", "raw/nadare.log"} <= names
        assert f"raw/nte/{paths_made[2].name}" in names
        assert f"raw/nte/{paths_made[1].name}" in names
        # Oldest run (idx=0) was dropped first!
        assert f"raw/nte/{paths_made[0].name}" not in names


def test_report_dialog_has_diagnostic_bundle_button_and_summary_note(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs, folders = _setup_fixture(tmp_path)
    target = tmp_path / "from-report.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))

    dlg = ReportDialog(None, "nte", logs_dir=logs, game_folders=folders)
    try:
        dlg.set_report("# Nadare support report\nDistro: Fedora\n")
        assert hasattr(dlg, "bundle_button")
        assert "diagnostic bundle" in dlg.bundle_button.text().lower()
        # Plain list of what is included and what is hidden.
        labels_text = " ".join(lb.text().lower() for lb in dlg.findChildren(type(dlg.intro_label)))
        assert "included" in labels_text and "hidden" in labels_text

        dlg.bundle_button.click()
        assert target.is_file()
        with zipfile.ZipFile(target) as zf:
            names = set(zf.namelist())
            assert {"README.txt", "report.txt", "timeline.txt", "raw/nadare.log"} <= names
    finally:
        dlg.close()


def test_logs_dialog_save_zip_writes_unified_diagnostic_bundle(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs, folders = _setup_fixture(tmp_path)
    target = tmp_path / "from-logs.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))

    dlg = LogsDialog(
        ["nte", "wuwa"], profile="nte", directory=logs, follow=False, game_folders=folders
    )
    try:
        dlg.zip_btn.click()
        assert target.is_file()
        with zipfile.ZipFile(target) as zf:
            names = set(zf.namelist())
            assert {"README.txt", "report.txt", "timeline.txt", "raw/nadare.log"} <= names
            assert not any("wuwa" in n for n in names)
    finally:
        dlg.close()
