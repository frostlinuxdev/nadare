# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 sec10: the saved support report is private from the moment it exists."""

from __future__ import annotations

import os
from pathlib import Path


def _save(dialog, target: Path, monkeypatch) -> None:
    from PyQt6.QtWidgets import QFileDialog

    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    dialog.save_button.click()


def test_the_report_is_never_readable_by_others_while_it_is_written(
    qapp, tmp_path, monkeypatch
) -> None:
    from nadare.gui.support_report import ReportDialog

    seen: list[tuple[str, int]] = []
    real_chmod = os.chmod

    def spy(path, mode, *args, **kwargs):
        # Before any permission change, every file in the folder must already be private.
        for entry in (p for p in tmp_path.iterdir() if p.is_file()):
            seen.append((entry.name, entry.stat().st_mode & 0o777))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", spy)
    old_umask = os.umask(0o022)
    try:
        dialog = ReportDialog(None, "demo")
        dialog.set_report("secret text")
        target = tmp_path / "out.txt"
        _save(dialog, target, monkeypatch)
    finally:
        os.umask(old_umask)
    assert target.read_text(encoding="utf-8") == "secret text"
    assert os.stat(target).st_mode & 0o777 == 0o600
    assert seen, "the save path no longer sets the mode explicitly"
    assert all(mode & 0o077 == 0 for _, mode in seen), seen


def test_overwriting_an_older_readable_report_makes_it_private(qapp, tmp_path, monkeypatch) -> None:
    from nadare.gui.support_report import ReportDialog

    target = tmp_path / "out.txt"
    target.write_text("old", encoding="utf-8")
    target.chmod(0o644)
    dialog = ReportDialog(None, "demo")
    dialog.set_report("new text")
    _save(dialog, target, monkeypatch)
    assert target.read_text(encoding="utf-8") == "new text"
    assert os.stat(target).st_mode & 0o777 == 0o600
