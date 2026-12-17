# SPDX-License-Identifier: GPL-3.0-or-later
"""Start-up work does not import heavy command modules that the current command never uses."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _fresh_python(code: str) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return json.loads(result.stdout)


def test_app_import_does_not_load_operation_policy_or_flatpak_status():
    result = _fresh_python(
        """
import json
import sys
from nadare import app
heavy = [
    "nadare.core.operation_policy",
    "nadare.core.download",
    "nadare.core.vcredist",
    "nadare.core.flatpakreport",
]
print(json.dumps(sorted(name for name in heavy if name in sys.modules)))
"""
    )
    assert result == []


def test_main_window_import_does_not_load_the_found_copies_finder():
    result = _fresh_python(
        """
import json
import sys
from nadare.gui import main_window
print(json.dumps("nadare.core.gamefinder" in sys.modules))
"""
    )
    assert result is False


def test_main_window_import_does_not_load_the_add_game_wizard():
    result = _fresh_python(
        """
import json
import sys
from nadare.gui import main_window
print(json.dumps("nadare.gui.add_game" in sys.modules))
"""
    )
    assert result is False


def test_app_import_and_parser_do_not_load_logs_command_modules():
    result = _fresh_python(
        """
import json
import sys
from nadare import app
app.build_parser()
heavy = [
    "nadare.core.report",
    "nadare.core.logview",
    "nadare.core.logfmt",
    "nadare.core.gamelogs",
    "nadare.core.timeline",
]
print(json.dumps(sorted(name for name in heavy if name in sys.modules)))
"""
    )
    assert result == []
