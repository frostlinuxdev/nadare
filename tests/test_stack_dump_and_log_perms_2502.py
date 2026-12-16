# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2502: GUI stack dump registration, stacks rotation, and private masked logs."""

from __future__ import annotations

import faulthandler
import os
import signal
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from nadare.core import logging as nadare_logging
from nadare.core import movelog, paths, steamrt, userns
from nadare.core.config import Config


def test_gui_run_registers_sigusr1_stack_dump(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """gui.run() installs the SIGUSR1 stack dump handler without needing run_cli (#2502)."""
    from nadare import gui
    from nadare.core import imagecodec
    from nadare.gui import screenshots as screenshot_keys
    from nadare.gui import workers

    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("no SIGUSR1 on this platform")

    registered: list[tuple[int, object, bool]] = []
    signals_seen: list[int] = []

    def fake_register(signum, file=None, all_threads=True, chain=False):
        registered.append((signum, file, all_threads))

    def fake_signal(signum, handler):
        signals_seen.append(signum)
        return signal.SIG_DFL

    class _FakeApp:
        def exec(self) -> int:
            return 0

    class _FakeWindow:
        controller = None

        def deleteLater(self) -> None:  # noqa: N802 - Qt naming
            pass

    monkeypatch.setattr(faulthandler, "register", fake_register)
    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(gui, "_application", lambda: _FakeApp())
    monkeypatch.setattr(gui, "open_window", lambda *a, **k: _FakeWindow())
    monkeypatch.setattr(gui, "_install_signal_handlers", lambda _w: {})
    monkeypatch.setattr(gui, "_restore_signal_handlers", lambda _p: None)
    monkeypatch.setattr(
        screenshot_keys, "install", lambda _parent: SimpleNamespace(shutdown=lambda: None)
    )
    monkeypatch.setattr(workers, "wait_detached", lambda _ms: True)
    monkeypatch.setattr(imagecodec, "close", lambda: True)
    monkeypatch.setattr(paths, "logs_dir", lambda: tmp_path / "logs")

    cfg = Config.load(tmp_path / "config.json")
    cfg.data["lock_to_single_instance"] = False

    previous_stream = nadare_logging._stack_dump_file
    nadare_logging._stack_dump_file = None
    try:
        assert gui.run(config=cfg) == 0
        assert len(registered) == 1
        signum, stream, all_threads = registered[0]
        assert signum == signal.SIGUSR1
        assert all_threads is True
        expected = tmp_path / "logs" / nadare_logging.STACKS_FILE
        assert expected.exists()
        assert os.fstat(stream.fileno()).st_ino == expected.stat().st_ino
    finally:
        if nadare_logging._stack_dump_file is not None:
            nadare_logging._stack_dump_file.close()
        nadare_logging._stack_dump_file = previous_stream


def test_install_stack_dump_is_skipped_off_main_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off the main thread install_stack_dump does not register or create the file (#2502)."""
    target = tmp_path / "nadare-stacks.log"
    called: list[object] = []
    monkeypatch.setattr(faulthandler, "register", lambda *a, **k: called.append(a))
    result: list[Path | None] = []

    def worker() -> None:
        result.append(nadare_logging.install_stack_dump(target))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert result == [None]
    assert called == []
    assert not target.exists()


def test_install_stack_dump_rotates_at_1mib_keeping_one_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oversized nadare-stacks.log rotates to .1 (max one backup) at 1 MiB (#2502)."""
    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("no SIGUSR1 on this platform")

    monkeypatch.setattr(faulthandler, "register", lambda *a, **k: None)
    target = tmp_path / nadare_logging.STACKS_FILE
    backup = tmp_path / f"{nadare_logging.STACKS_FILE}.1"

    assert nadare_logging.STACKS_MAX_BYTES == 1024 * 1024

    # Under the 1 MiB cap: file stays in place and no .1 is created.
    small = b"small dump\n"
    target.write_bytes(small)
    previous = nadare_logging._stack_dump_file
    nadare_logging._stack_dump_file = None
    try:
        assert nadare_logging.install_stack_dump(target) == target
        assert not backup.exists()
        assert target.read_bytes() == small

        # Existing older .1 is replaced when target reaches 1 MiB; no .2 is ever created.
        backup.write_bytes(b"ancient backup\n")
        oversized = b"x" * nadare_logging.STACKS_MAX_BYTES
        target.write_bytes(oversized)
        old_umask = os.umask(0o022)
        try:
            assert nadare_logging.install_stack_dump(target) == target
        finally:
            os.umask(old_umask)
        assert backup.exists()
        assert backup.read_bytes() == oversized
        assert (backup.stat().st_mode & 0o777) == 0o600
        assert target.stat().st_size == 0
        assert (target.stat().st_mode & 0o777) == 0o600
        assert not (tmp_path / f"{nadare_logging.STACKS_FILE}.2").exists()
    finally:
        if nadare_logging._stack_dump_file is not None:
            nadare_logging._stack_dump_file.close()
        nadare_logging._stack_dump_file = previous


def test_movelog_writes_private_0600_file_and_masks_secrets(tmp_path: Path) -> None:
    """Move logs are mode 0600 and mask secrets in both write() and append() (#2502)."""
    old_umask = os.umask(0o022)
    try:
        path = movelog.write(
            "sample",
            title="Demo token=titleSecret99",
            src=tmp_path / "token=srcSecret88" / "game",
            dst=tmp_path / "dst",
            how="copied password=howSecret77",
            outcome="failed: x7Kp2QmZ9wLr authorization: Bearer topSecret66",
            logs=tmp_path / "logs",
            now=datetime(2026, 12, 15, 10, 0, 0),
        )
        assert path is not None
        assert (path.stat().st_mode & 0o777) == 0o600

        movelog.append(path, "original kept: refresh_token=appendSecret55 x7Kp2QmZ9wLr")
        assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        os.umask(old_umask)

    text = path.read_text(encoding="utf-8")
    for secret in (
        "titleSecret99",
        "srcSecret88",
        "howSecret77",
        "topSecret66",
        "appendSecret55",
        "x7Kp2QmZ9wLr",
    ):
        assert secret not in text, f"unmasked secret {secret!r} in:\n{text}"
    # Shared RunLog header + structured body and end line (#2504).
    lines = text.splitlines()
    assert lines[0].startswith("===== 2026-12-15T10:00:00 move (")
    assert any(ln.startswith("run_id: ") for ln in lines)
    assert any("from: " in ln for ln in lines)
    assert any("to: " in ln for ln in lines)
    assert any("how: " in ln for ln in lines)
    assert any("[end] outcome=ok" in ln for ln in lines)
    assert lines[-1].startswith("original kept: ")


def test_steamrt_writes_private_0600_file_and_masks_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """steam-runtime-system-info.log is mode 0600 and masks secrets (#2502)."""
    build = tmp_path / "umu" / "steamrt4"
    bwrap = build / "pressure-vessel" / "libexec" / "steam-runtime-tools-0" / "srt-bwrap"
    bwrap.parent.mkdir(parents=True)
    bwrap.write_text("#!/bin/sh\n", encoding="utf-8")
    tool = build / "files" / "usr" / "bin" / "steam-runtime-system-info"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(userns, "srt_bwrap_paths", lambda: [str(bwrap)])

    logs = tmp_path / "logs"
    logs.mkdir()
    existing = logs / steamrt.LOG_NAME
    existing.write_text("stale", encoding="utf-8")
    existing.chmod(0o644)

    stdout = (
        "System information:\n"
        "  STEAM_TOKEN=superSecretSteam123\n"
        "  url=https://user:myPass99@example.test/a?sig=signedSecret44\n"
    )
    old_umask = os.umask(0o022)
    try:
        target = steamrt.save_report(
            logs,
            run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout),
        )
    finally:
        os.umask(old_umask)

    assert (target.stat().st_mode & 0o777) == 0o600
    text = target.read_text(encoding="utf-8")
    assert text.startswith("System information:\n")
    for secret in ("superSecretSteam123", "myPass99", "signedSecret44"):
        assert secret not in text, f"unmasked secret {secret!r} in:\n{text}"
