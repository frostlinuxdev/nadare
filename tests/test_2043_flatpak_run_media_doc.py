# SPDX-License-Identifier: GPL-3.0-or-later
"""#2043: the troubleshooting page explains the dead-share bwrap error and its one-line fix."""

from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "docs" / "TROUBLESHOOTING.md"


def test_troubleshooting_names_the_bwrap_run_media_error_and_the_override():
    text = DOC.read_text()
    assert 'remount "/run/media/' in text
    fix = "--nofilesystem=/run/media --filesystem=/run/media/<user> io.github.frostlinuxdev.Nadare"
    assert fix in text
