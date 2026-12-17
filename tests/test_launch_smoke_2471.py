# SPDX-License-Identifier: GPL-3.0-or-later
"""#2471: validate release observations without starting a real game."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from nadare.core import protoncmd

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_launch_smoke.py"


def _check(record, *, package="flatpak", sandbox="on", mode="proton", game_id="none"):
    assert SCRIPT.is_file()
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--package",
            package,
            "--sandbox",
            sandbox,
            "--mode",
            mode,
            "--game-id",
            game_id,
            "--build",
            "rc-test",
            "--runner",
            "runner-test",
            "--runtime",
            "runtime-test",
            "--exe",
            "Main.exe",
        ],
        input=json.dumps(record),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )


def _sample(**changes):
    return {
        "package": "flatpak",
        "sandbox": True,
        "build": "rc-test",
        "runner": "runner-test",
        "runtime": "runtime-test",
        "route": "direct",
        "verb": "waitforexitandrun",
        "umu_id": "umu-default",
        "main_exe": "Main.exe",
        "rendered": True,
        "alive_seconds": 30.1,
        "stop": "clean",
        "remaining": 0,
        "log": "Game started",
        "complete": True,
        **changes,
    }


@pytest.mark.parametrize(
    ("game_id", "prefix"),
    [("none", "Mongil"), ("none", "Arknights2"), ("0", "Zero"), ("umu-endfield", "Endfield")],
)
def test_direct_proton_id_and_verb_from_game_launch(game_id, prefix):
    env = {"STEAM_COMPAT_DATA_PATH": f"/test/{prefix}"}
    if game_id != "none":
        env["GAMEID"] = game_id
    argv = protoncmd.as_game(["/runner/proton", "run", "Main.exe"], env)
    result = _check(_sample(verb=argv[1], umu_id=env.get("UMU_ID")), game_id=game_id)
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True
    wrong = _check(_sample(umu_id="umu-unrelated"), game_id=game_id)
    assert wrong.returncode == 1 and "umu_id" in json.loads(wrong.stdout)["errors"]


@pytest.mark.parametrize(
    ("package", "sandbox", "mode", "route"),
    [
        ("appimage", "on", "proton", "umu"),
        ("appimage", "off", "proton", "umu"),
        ("flatpak", "off", "proton", "umu"),
        ("flatpak", "off", "fallback", "direct"),
        ("appimage", "on", "wine", "wine"),
        ("flatpak", "off", "native", "native"),
    ],
)
def test_package_matrix_requires_the_observed_route(package, sandbox, mode, route):
    opts = dict(package=package, sandbox=sandbox, mode=mode)
    fields = dict(verb=None, umu_id=None) if mode in ("wine", "native") else {}
    record = _sample(package=package, sandbox=sandbox == "on", route=route, **fields)
    assert _check(record, **opts).returncode == 0
    record["route"] = "umu" if route != "umu" else "direct"
    assert _check(record, **opts).returncode == 1
    if fields:
        record.update(route=route, umu_id="umu-default")
        assert _check(record, **opts).returncode == 1


@pytest.mark.parametrize(
    ("key", "wrong"),
    [
        ("build", "stale"),
        ("package", "appimage"),
        ("sandbox", False),
        ("sandbox", 1),
        ("runner", "other"),
        ("runtime", "other"),
        ("verb", "run"),
        ("route", "umu"),
        ("umu_id", None),
        ("main_exe", "Launcher.exe"),
        ("rendered", False),
        ("alive_seconds", 29.99),
        ("alive_seconds", float("inf")),
        ("alive_seconds", "31"),
        ("stop", "forced"),
        ("remaining", 1),
        ("remaining", False),
        ("complete", False),
        ("log", "Traceback (most recent call last):\nprivate-marker"),
        ("log", "ProtonFixes ERROR: private-marker"),
        ("log", "pressure-vessel-wrap[123]: E: private-marker"),
        ("log", "steam-runtime-launcher-service[123]: E: private-marker"),
        ("log", "Failed to connect to session bus: private-marker"),
    ],
)
def test_fail_closed_without_echoing_input(key, wrong):
    result = _check(_sample(**{key: wrong}))
    assert result.returncode == 1
    assert "private-marker" not in result.stdout + result.stderr
    assert key in json.loads(result.stdout)["errors"]


def test_missing_evidence_and_impossible_fallback_are_rejected():
    partial = _sample()
    del partial["stop"]
    assert _check(partial).returncode == 1
    assert _check(_sample(), mode="fallback").returncode != 0
    assert _check([]).returncode != 0


def test_successful_runtime_check_is_not_an_error():
    assert _check(_sample(log="ProtonFixes: checks finished without errors")).returncode == 0
