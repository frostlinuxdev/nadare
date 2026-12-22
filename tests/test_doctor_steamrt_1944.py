# SPDX-License-Identifier: GPL-3.0-or-later
"""#1944: ``nadare doctor`` saves the Steam Runtime's own system report."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.app import run_cli
from nadare.core import gamesandbox, graphics, process, runners, sandbox, steamrt, userns
from nadare.core import paths as core_paths


@pytest.fixture(autouse=True)
def _a_sandbox(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    located = gamesandbox.Located("/usr/bin/bwrap", "system", True)
    monkeypatch.setattr(gamesandbox, "locate", lambda *, record: located)


def _runtime(tmp_path: Path, relative: str = "files/usr/bin/steam-runtime-system-info"):
    build = tmp_path / "umu" / "steamrt4"
    bwrap = build / "pressure-vessel" / "libexec" / "steam-runtime-tools-0" / "srt-bwrap"
    bwrap.parent.mkdir(parents=True)
    bwrap.write_text("#!/bin/sh\n")
    tool = build / relative
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    return build, bwrap, tool


def test_it_finds_the_tool_next_to_the_runtime_the_sandbox_already_uses(
    tmp_path, monkeypatch
):
    _build, bwrap, tool = _runtime(tmp_path)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])
    assert steamrt.find_tool() == tool


@pytest.mark.parametrize(
    "relative",
    [
        "files/usr/bin/steam-runtime-system-info",
        "files/bin/steam-runtime-system-info",
        "pressure-vessel/bin/steam-runtime-system-info",
        "bin/steam-runtime-system-info",
    ],
)
def test_the_runtime_layouts_that_carry_the_tool_are_all_searched(
    tmp_path, monkeypatch, relative
):
    _build, bwrap, tool = _runtime(tmp_path, relative)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])
    assert steamrt.find_tool() == tool


def test_the_host_side_copy_is_preferred_over_the_containers(tmp_path, monkeypatch):
    build, bwrap, _container = _runtime(
        tmp_path, "files/usr/bin/steam-runtime-system-info"
    )
    host = build / "pressure-vessel" / "bin" / "steam-runtime-system-info"
    host.parent.mkdir(parents=True)
    host.write_text("#!/bin/sh\n")
    host.chmod(0o755)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])
    assert steamrt.find_tool() == host


def test_a_runtime_without_the_tool_reports_why(tmp_path, monkeypatch):
    _build, bwrap, _tool = _runtime(tmp_path)
    _tool.unlink()
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])
    with pytest.raises(steamrt.Skipped) as exc:
        steamrt.save_report(tmp_path / "logs", run=lambda *a, **k: None)
    assert "no steam-runtime-system-info" in str(exc.value)


def test_no_runtime_at_all_reports_why(tmp_path, monkeypatch):
    monkeypatch.setattr(userns, "srt_bwrap_paths", list)
    with pytest.raises(steamrt.Skipped) as exc:
        steamrt.save_report(tmp_path / "logs", run=lambda *a, **k: None)
    assert "no Steam Runtime" in str(exc.value)


def test_it_runs_verbose_with_a_timeout_and_writes_the_output(tmp_path, monkeypatch):
    _build, bwrap, tool = _runtime(tmp_path)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])
    seen: dict[str, object] = {}

    def run(argv, **kwargs):
        seen.update(argv=list(argv), **kwargs)
        return SimpleNamespace(returncode=0, stdout="System information:\n  Runtime: ok\n")

    log = steamrt.save_report(tmp_path / "logs", run=run)

    assert seen["argv"][0] == "/usr/bin/bwrap"  # never on the host itself (#2598)
    assert seen["argv"][-2:] == [str(tool), "--verbose"]
    assert seen["timeout"] == steamrt.TIMEOUT_SECONDS
    assert log == tmp_path / "logs" / steamrt.LOG_NAME
    assert "System information:" in log.read_text(encoding="utf-8")
    assert "Runtime: ok" in log.read_text(encoding="utf-8")


def test_a_timeout_is_skipped_and_leaves_no_log(tmp_path, monkeypatch):
    _build, bwrap, tool = _runtime(tmp_path)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])

    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 30))

    with pytest.raises(steamrt.Skipped) as exc:
        steamrt.save_report(tmp_path / "logs", run=run)
    assert "timed out" in str(exc.value)
    assert not (tmp_path / "logs" / steamrt.LOG_NAME).exists()


def _quiet(monkeypatch) -> None:
    monkeypatch.setattr(graphics, "vulkan_info", lambda **k: graphics.VulkanInfo(True))
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: True)
    monkeypatch.setattr(process, "which", lambda name, **k: "/usr/bin/umu-run")
    monkeypatch.setattr(runners, "all_runners", list)


def test_the_default_log_folder_is_the_existing_log_directory(tmp_path, monkeypatch):
    _build, bwrap, tool = _runtime(tmp_path)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])

    log = steamrt.save_report(
        run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="System information:\n")
    )

    assert log == core_paths.logs_dir() / steamrt.LOG_NAME
    assert log.read_text(encoding="utf-8") == "System information:\n"


def test_doctor_prints_the_path_of_the_saved_log(tmp_path, monkeypatch, capsys):
    _quiet(monkeypatch)
    log = tmp_path / "logs" / steamrt.LOG_NAME
    monkeypatch.setattr(steamrt, "save_report", lambda *a, **k: log)

    assert run_cli(["doctor"]) == 0
    out = capsys.readouterr().out
    assert f"Steam Runtime info: {log}" in out


def test_doctor_stays_green_when_the_tool_cannot_be_started(
    tmp_path, monkeypatch, capsys
):
    _quiet(monkeypatch)

    def boom(*args, **kwargs):
        raise OSError("cannot execute")

    monkeypatch.setattr(steamrt, "save_report", boom)

    assert run_cli(["doctor", "--strict"]) == 0
    out = capsys.readouterr().out
    assert "Steam Runtime info: skipped" in out
    assert "cannot execute" in out


def test_doctor_uses_the_real_log_folder_by_default(tmp_path, monkeypatch, capsys):
    """The default is the existing log directory: no new folder is invented."""
    _quiet(monkeypatch)
    created: list[Path] = []

    def fake_save(logs=None, **kwargs):
        created.append(core_paths.logs_dir() if logs is None else logs)
        return core_paths.logs_dir() / steamrt.LOG_NAME

    monkeypatch.setattr(steamrt, "save_report", fake_save)
    assert run_cli(["doctor"]) == 0
    assert created == [core_paths.logs_dir()]
