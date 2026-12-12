# SPDX-License-Identifier: GPL-3.0-or-later
"""The GUI copies the profiles under the config lock (#2322 architecture 1).

A worker's save resizes ``config.profiles`` in place under ``config.locked()``. A copy taken
on the GUI thread without the lock could meet a dict mid-resize ("dictionary changed size
during iteration") or a half-written profile.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from nadare.core.config import Config

GUI = Path(__file__).resolve().parents[1] / "src" / "nadare" / "gui"


def _config(tmp_path: Path) -> Config:
    cfg = Config.load(tmp_path / "config.json")
    cfg.profiles["a"] = {"backend": "x", "extra_env": {"K": "1"}}
    return cfg


def test_profiles_copy_is_deep(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    copied = cfg.profiles_copy()
    assert copied == cfg.profiles
    copied["a"]["extra_env"]["K"] = "2"
    copied["b"] = {}
    assert cfg.profiles["a"]["extra_env"]["K"] == "1"
    assert "b" not in cfg.profiles


def test_profiles_copy_waits_for_a_save_in_progress(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    holding = threading.Event()
    release = threading.Event()

    def worker_save() -> None:
        with cfg.locked():
            holding.set()
            release.wait(5)
            cfg.profiles["b"] = {"backend": "y"}

    thread = threading.Thread(target=worker_save)
    thread.start()
    assert holding.wait(5)
    result: dict = {}
    reader = threading.Thread(target=lambda: result.update(cfg.profiles_copy()))
    reader.start()
    time.sleep(0.2)
    assert reader.is_alive(), "the copy must wait for the lock holder"
    release.set()
    thread.join(5)
    reader.join(5)
    assert set(result) == {"a", "b"}


def test_the_gui_does_not_copy_the_live_profiles_without_the_lock() -> None:
    unlocked = re.compile(
        r"dict\(self\.config\.profiles\)|self\.config\.profiles\.items\(\)"
        r"|dict\(config\.profiles\)"
    )
    found = [
        f"{path.relative_to(GUI)}:{number}"
        for path in sorted(GUI.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if unlocked.search(line)
    ]
    assert found == [], "use config.profiles_copy(): " + ", ".join(found)
