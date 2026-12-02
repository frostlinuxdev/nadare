# SPDX-License-Identifier: GPL-3.0-or-later
"""Strinova's config.ini is synced before it replaces the old one (audit 11-30, P11 F7).

It was written to a temp file and renamed with no fsync. A power cut right after can leave a
zero-length config.ini, and the launcher then starts as if the game were not installed.
"""

from __future__ import annotations

import os

from nadare.core import strinova_launcher as sl


def test_the_new_config_is_on_disk_before_the_rename(tmp_path, monkeypatch):
    path = tmp_path / "config.ini"
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: events.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(os, "replace", lambda a, b: events.append("replace") or real_replace(a, b))
    assert sl._merge_config(path, "1.2.3")
    assert "fsync" in events and events.index("fsync") < events.index("replace")
    assert b"CurrentGameVersion=1.2.3" in path.read_bytes()
    assert not [p for p in tmp_path.iterdir() if p != path and "config.ini" in p.name]


def test_an_existing_config_keeps_its_permissions(tmp_path):
    path = tmp_path / "config.ini"
    path.write_bytes(b"[General]\r\n")
    path.chmod(0o644)
    sl._merge_config(path, "1.2.3")
    assert path.stat().st_mode & 0o777 == 0o644
