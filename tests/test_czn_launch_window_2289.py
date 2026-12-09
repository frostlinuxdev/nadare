# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""CZN launch window detection on Wayland + WineD3D inside the Sandbox (#2289)."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from _backend_helpers import make_context

from nadare.backends.czn.backend import CznBackend
from nadare.backends.czn.backend_parts import launching as czn_launching
from nadare.core import launch_window
from nadare.core.config import Config
from nadare.gui import workers


def _fake_proc_entry(
    proc_root: Path,
    pid: int,
    argv: list[str],
    *,
    ppid: int = 1,
    ns_pid: int | None = None,
    maps: str = "",
    fds: dict[str, str] | None = None,
) -> Path:
    entry = proc_root / str(pid)
    entry.mkdir(parents=True)
    (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (entry / "stat").write_text(f"{pid} (wine64) S {ppid} 0 0")
    if ns_pid is not None:
        (entry / "status").write_text(f"Name:\twine64\nNSpid:\t{pid}\t{ns_pid}\n")
    else:
        (entry / "status").write_text(f"Name:\twine64\nNSpid:\t{pid}\n")
    (entry / "maps").write_text(maps)
    fd_dir = entry / "fd"
    fd_dir.mkdir()
    for name, target in (fds or {}).items():
        os.symlink(target, fd_dir / name)
    return entry


def test_czn_exposes_game_pids_for_launch_window(tmp_path, monkeypatch):
    """CznBackend.game_pids() returns the game's own pids, not None, stub, or crashpad."""
    backend = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(tmp_path / "prefix")}))
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    shield_win = "Z:" + str(backend.shield()).replace("/", "\\")
    crashpad_win = "Z:" + str(backend.game_dir() / "bin" / "crashpad_handler.exe").replace(
        "/", "\\"
    )

    _fake_proc_entry(
        proc_root,
        500,
        [r"C:\Stove\czn_pcsdk_stub.exe", r"Z:\tmp\session.json", "--launch", shield_win],
        ns_pid=5,
    )
    _fake_proc_entry(proc_root, 501, [crashpad_win], ppid=502, ns_pid=14)
    _fake_proc_entry(proc_root, 502, [shield_win], ppid=500, ns_pid=12)

    monkeypatch.setattr(czn_launching, "PROC_ROOT", proc_root)
    pids_fn = backend.game_pids()
    assert pids_fn is not None
    assert pids_fn() == [502]


def test_czn_wayland_wined3d_sandboxed_graphics_fallback_fires(tmp_path, monkeypatch):
    """On Wayland + WineD3D in a PID namespace, the wined3d.dll maps fallback fires."""
    backend = CznBackend(
        make_context(
            tmp_path,
            "stove-czn",
            {"prefix": str(tmp_path / "prefix"), "secure_mode": True},
        )
    )
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    game_win = "Z:" + str(backend.game_dir() / "bin" / "ChaosZeroNightmare.exe").replace("/", "\\")
    wined3d_map = (
        "7f000000-7f100000 r-xp 00000000 00:00 0 "
        "/home/user/.steam/compatibilitytools.d/GE-Proton11-14/files/lib/wine/x86_64-windows/wined3d.dll\n"
    )
    _fake_proc_entry(proc_root, 502, [game_win], ppid=500, ns_pid=12, maps=wined3d_map)

    monkeypatch.setattr(czn_launching, "PROC_ROOT", proc_root)
    pids_fn = workers._game_pids(backend)
    assert pids_fn is not None

    evidence = launch_window.WindowEvidence(set(), proc_root=proc_root)
    assert not evidence.seen(pids_fn(), launch_window.GRAPHICS_GRACE - 0.1, {})
    assert evidence.seen(pids_fn(), launch_window.GRAPHICS_GRACE, {})


def test_czn_wayland_dri_fd_fallback_fires_for_sandboxed_child(tmp_path, monkeypatch):
    """A sandboxed child of the CZN shield opening /dev/dri/renderD128 triggers seen()."""
    backend = CznBackend(
        make_context(
            tmp_path,
            "stove-czn",
            {"prefix": str(tmp_path / "prefix"), "secure_mode": True},
        )
    )
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    shield_win = "Z:" + str(backend.shield()).replace("/", "\\")
    _fake_proc_entry(proc_root, 502, [shield_win], ppid=500, ns_pid=12)
    _fake_proc_entry(
        proc_root,
        503,
        [r"C:\ProgramData\Smilegate\Games\ChaosZeroNightmare\bin\ChaosZeroNightmare.exe"],
        ppid=502,
        ns_pid=19,
        fds={"3": "/dev/dri/renderD128"},
    )

    monkeypatch.setattr(czn_launching, "PROC_ROOT", proc_root)
    pids_fn = backend.game_pids()
    assert pids_fn is not None

    evidence = launch_window.WindowEvidence(set(), proc_root=proc_root)
    assert evidence.seen(pids_fn(), launch_window.GRAPHICS_GRACE, {})


def test_czn_worker_launch_emits_window_seen_on_wayland_wined3d(tmp_path, monkeypatch):
    """BackendWorker launch for CZN emits window_seen on Wayland + WineD3D."""
    backend = CznBackend(
        make_context(
            tmp_path,
            "stove-czn",
            {"prefix": str(tmp_path / "prefix"), "secure_mode": True},
        )
    )
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    game_win = "Z:" + str(backend.game_dir() / "bin" / "ChaosZeroNightmare.exe").replace("/", "\\")
    _fake_proc_entry(
        proc_root,
        502,
        [game_win],
        ns_pid=12,
        maps="/proton/files/lib/wine/x86_64-windows/wined3d.dll\n",
    )

    monkeypatch.setattr(czn_launching, "PROC_ROOT", proc_root)
    monkeypatch.setattr(launch_window, "x11_windows", lambda: {})
    monkeypatch.setattr(launch_window, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(launch_window, "GRAPHICS_GRACE", 0.0)
    real_evidence = launch_window.WindowEvidence
    monkeypatch.setattr(
        launch_window,
        "WindowEvidence",
        lambda baseline, *, game_processes=None: real_evidence(
            baseline, proc_root=proc_root, game_processes=game_processes
        ),
    )

    seen_event = threading.Event()
    worker = workers.BackendWorker(Config(), "czn", "launch")
    emitted: list[str] = []

    def record(event):
        emitted.append(event.kind)
        if event.kind == "window_seen":
            seen_event.set()

    monkeypatch.setattr(worker, "_on_event", record)

    def fake_play(_backend):
        seen_event.wait(timeout=1.0)
        return 0

    monkeypatch.setattr(workers.launchgate, "play", fake_play)
    assert worker._dispatch(backend) == 0
    assert "window_seen" in emitted
