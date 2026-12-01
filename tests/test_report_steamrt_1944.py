# SPDX-License-Identifier: GPL-3.0-or-later
"""#1944: the support report carries the Steam Runtime's system log."""

from __future__ import annotations

from nadare.core import steamrt
from nadare.core.report import build_report


def test_the_support_report_includes_the_steam_runtime_log(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / steamrt.LOG_NAME).write_text(
        "System information:\n  Runtime: steamrt4\n", encoding="utf-8"
    )

    report = build_report(
        {"profiles": {}, "active_profile": ""},
        logs_path=logs,
        profiles_path=tmp_path / "profiles",
        run_command=lambda *a, **k: "unavailable",
        proc_root=tmp_path / "proc",
    )

    assert f"### {steamrt.LOG_NAME}" in report
    assert "Runtime: steamrt4" in report
