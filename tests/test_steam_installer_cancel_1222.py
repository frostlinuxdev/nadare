# SPDX-License-Identifier: GPL-3.0-or-later
"""Cancel stops a running WebView2 installer in a Steam game's prefix."""

from __future__ import annotations

import os
import threading
import time

from test_steam_wiring import E7, _e7_tree, _Edges

from nadare.core import process
from nadare.core.events import Cancel
from nadare.gui import steam_wiring


def test_cancel_stops_an_installer_that_hangs(tmp_path, monkeypatch):
    root, _prefix, _proton = _e7_tree(tmp_path)
    real_run = process.run
    _Edges(monkeypatch)
    monkeypatch.setattr(process, "run", real_run)
    pid_file = tmp_path / "pid"
    monkeypatch.setattr(
        steam_wiring.steamrun,
        "installer_command",
        lambda **kw: (
            ["/bin/sh", "-c", f"echo $$ > {pid_file}; exec sleep 20"],
            {"PATH": "/usr/bin:/bin"},
        ),
    )
    token = Cancel()

    def cancel_when_started():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (
            pid_file.exists() and pid_file.read_text().strip()
        ):
            time.sleep(0.02)
        token.cancel()

    threading.Thread(target=cancel_when_started, daemon=True).start()
    started = time.monotonic()
    result = steam_wiring.install_webview2(E7, root=root, cancel=token)
    assert time.monotonic() - started < 15
    assert not result.ok and result.line.startswith("Cancelled")
    assert result.backup is not None and result.backup.is_dir()
    pid = int(pid_file.read_text())
    assert not os.path.exists(f"/proc/{pid}")
