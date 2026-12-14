# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Inside the Flatpak, pressure-vessel must not probe i386 helpers.

The Flatpak dropped ``--allow=multiarch``, ``Compat.i386`` and ``GL32`` (#2290), so
Flatpak's seccomp kills ``i386-linux-gnu-detect-lib`` and
``i386-linux-gnu-detect-platform`` with ``SIGSYS`` on every Sandbox-off ``umu-run`` launch.

``steamrt4/run`` unconditionally exports ``PRESSURE_VESSEL_ARCHITECTURES`` with both x86
architectures before execing
``${PRESSURE_VESSEL_PREFIX:-$here/pressure-vessel}/bin/pressure-vessel-unruntime``.
Pointing ``PRESSURE_VESSEL_PREFIX`` at a tiny wrapper in the Flatpak overrides
``PRESSURE_VESSEL_ARCHITECTURES=x86_64-linux-gnu`` right after ``steamrt4/run`` sets it,
skipping i386 probing while leaving AppImage and native launches untouched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import (
    flatpakgl,
    paths,
    protoncmd,
    pvlocales,
    sandbox,
    steamrtbox,
    steamrun,
    umu,
    umucheck,
    umuprefix,
)


def _stub_umu(monkeypatch):
    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: "/x/umu-run")
    monkeypatch.setattr(umu, "prepare_runtime", lambda *a, **k: True)
    monkeypatch.setattr(umucheck, "refuse_if_changed", lambda *a, **k: None)
    monkeypatch.setattr(umuprefix, "repair_users", lambda *a: None)
    monkeypatch.setattr(umuprefix, "kept_links", lambda *a: [])
    monkeypatch.setattr(pvlocales, "prepare", lambda *a: {})


def test_proton_argv_umu_sets_pv_prefix_wrapper_in_flatpak(tmp_path, monkeypatch):
    _stub_umu(monkeypatch)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    cache = tmp_path / "cache"
    monkeypatch.setattr(paths, "cache_dir", lambda: cache)
    env: dict[str, str] = {}
    protoncmd.proton_argv(
        ["game.exe"],
        proton=tmp_path / "proton",
        prefix=tmp_path,
        env=env,
        emit=lambda _e: None,
    )
    prefix = Path(env["PRESSURE_VESSEL_PREFIX"])
    assert prefix == cache / "pv-x86_64"
    wrapper = prefix / "bin" / "pressure-vessel-unruntime"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    text = wrapper.read_text()
    assert "export PRESSURE_VESSEL_ARCHITECTURES=x86_64-linux-gnu" in text
    assert "unset PRESSURE_VESSEL_PREFIX" in text
    assert '${PRESSURE_VESSEL_RUNTIME_BASE}/pressure-vessel/bin/pressure-vessel-unruntime' in text


def test_proton_argv_umu_leaves_pv_prefix_unset_outside_flatpak(tmp_path, monkeypatch):
    _stub_umu(monkeypatch)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    cache = tmp_path / "cache"
    monkeypatch.setattr(paths, "cache_dir", lambda: cache)
    env: dict[str, str] = {}
    protoncmd.proton_argv(
        ["game.exe"],
        proton=tmp_path / "proton",
        prefix=tmp_path,
        env=env,
        emit=lambda _e: None,
    )
    assert "PRESSURE_VESSEL_PREFIX" not in env
    assert not (cache / "pv-x86_64").exists()


def test_proton_argv_umu_preserves_user_architectures_and_prefix(tmp_path, monkeypatch):
    _stub_umu(monkeypatch)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")

    env_arch = {"PRESSURE_VESSEL_ARCHITECTURES": "x86_64-linux-gnu:i386-linux-gnu"}
    protoncmd.proton_argv(
        ["game.exe"],
        proton=tmp_path / "proton",
        prefix=tmp_path,
        env=env_arch,
        emit=lambda _e: None,
    )
    assert env_arch["PRESSURE_VESSEL_ARCHITECTURES"] == "x86_64-linux-gnu:i386-linux-gnu"
    assert "PRESSURE_VESSEL_PREFIX" not in env_arch

    env_prefix = {"PRESSURE_VESSEL_PREFIX": "/custom/pv"}
    protoncmd.proton_argv(
        ["game.exe"],
        proton=tmp_path / "proton",
        prefix=tmp_path,
        env=env_prefix,
        emit=lambda _e: None,
    )
    assert env_prefix["PRESSURE_VESSEL_PREFIX"] == "/custom/pv"


def test_steamrun_umu_sets_pv_prefix_in_flatpak(tmp_path, monkeypatch):
    monkeypatch.setattr(umu, "prepare_runtime", lambda *a, **k: True)
    monkeypatch.setattr(umucheck, "refuse_if_changed", lambda *a, **k: None)
    cache = tmp_path / "cache"
    monkeypatch.setattr(paths, "cache_dir", lambda: cache)

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    _argv, flatpak_env = steamrun.umu_run_command(
        umu_run="/x/umu-run",
        proton=tmp_path / "proton",
        compat_data=tmp_path,
        client_path=tmp_path,
        args=["setup.exe"],
        base_env={},
    )
    assert flatpak_env["PRESSURE_VESSEL_PREFIX"] == str(cache / "pv-x86_64")

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    _argv, native_env = steamrun.umu_run_command(
        umu_run="/x/umu-run",
        proton=tmp_path / "proton",
        compat_data=tmp_path,
        client_path=tmp_path,
        args=["setup.exe"],
        base_env={},
    )
    assert "PRESSURE_VESSEL_PREFIX" not in native_env


def test_steamrtbox_fetch_runtime_sets_pv_prefix_in_flatpak(tmp_path, monkeypatch):
    captured: list[dict[str, str]] = []
    monkeypatch.setattr(steamrtbox, "runtime_dir", lambda: None)
    monkeypatch.setattr(umu, "resolve", lambda *a, **k: "/x/umu-run")
    monkeypatch.setattr(umu, "runtime_base", lambda: tmp_path)
    cache = tmp_path / "cache"
    monkeypatch.setattr(paths, "cache_dir", lambda: cache)

    def fake_run(_argv, *, env, **_kw):
        captured.append(dict(env))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    steamrtbox.fetch_runtime(run=fake_run)
    assert captured[-1]["PRESSURE_VESSEL_PREFIX"] == str(cache / "pv-x86_64")

    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    steamrtbox.fetch_runtime(run=fake_run)
    assert "PRESSURE_VESSEL_PREFIX" not in captured[-1]


@pytest.mark.parametrize("base", ["valid", "unset", "missing", "custom-var"])
def test_wrapper_runs_the_selected_steamrt4_binary(tmp_path, monkeypatch, base):
    monkeypatch.setattr(flatpakgl, "wow64_needed", lambda: True)
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    env = {"UMU_FOLDERS_PATH": str(tmp_path / "runtime root")}
    runtime = Path(env["UMU_FOLDERS_PATH"]) / "umu/steamrt4"
    binary = runtime / "pressure-vessel/bin/pressure-vessel-unruntime"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$PRESSURE_VESSEL_ARCHITECTURES" "${PRESSURE_VESSEL_PREFIX-unset}" "$@"\n'
    )
    binary.chmod(0o755)
    flatpakgl.apply_pressure_vessel_arch(env)
    wrapper = Path(env["PRESSURE_VESSEL_PREFIX"]) / "bin/pressure-vessel-unruntime"
    if base in ("valid", "missing"):
        env["PRESSURE_VESSEL_RUNTIME_BASE"] = str(runtime if base == "valid" else tmp_path)
    if base in ("custom-var", "valid"):
        env["PRESSURE_VESSEL_VARIABLE_DIR"] = str(tmp_path / "custom/var")
    if base != "custom-var":
        del env["UMU_FOLDERS_PATH"]  # external umu, runtime known only to steamrt4/run
    variable_dir = env.get("PRESSURE_VESSEL_VARIABLE_DIR", runtime / "var")
    args = [f"--variable-dir={variable_dir}", "--", "game with spaces"]
    result = subprocess.run([wrapper, *args], env=env, text=True, capture_output=True, check=True)
    assert result.stdout.splitlines() == ["x86_64-linux-gnu", "unset", *args]
