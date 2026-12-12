# SPDX-License-Identifier: GPL-3.0-or-later
"""Regressions for audit findings C-06, C-08, C-09 and C-10."""

from __future__ import annotations

from _backend_helpers import make_context

from nadare.backends.script import ScriptBackend
from nadare.backends.wine import WineBackend


# ---- C-06 -------------------------------------------------------------------
def test_batch_script_resolves_the_same_base_for_status_and_launch(tmp_path, monkeypatch):
    ctx = make_context(tmp_path, "script", {"launch_exe": "run.bat"})
    script = ctx.data_dir() / "run.bat"
    script.write_text("@echo off\n")
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert ScriptBackend(ctx)._script() == script
    assert WineBackend(ctx)._target() == script
