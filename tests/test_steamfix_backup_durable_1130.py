# SPDX-License-Identifier: GPL-3.0-or-later
"""The prefix backup is on disk before it gets its finished name (audit 11-30, P10 F6)."""

from __future__ import annotations

from nadare.core import steamfix


def test_the_copy_is_flushed_before_the_rename(tmp_path, monkeypatch):
    prefix = tmp_path / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "drive_c" / "f").write_bytes(b"x")
    dest = tmp_path / "1.bak-pre-webview2"
    seen = []
    monkeypatch.setattr(steamfix.os, "sync", lambda: seen.append(dest.exists()))
    folders = []
    monkeypatch.setattr(steamfix.atomicfile, "sync_folder", folders.append)
    steamfix.make_backup(prefix, dest)
    assert seen == [False]  # flushed while still under the partial name
    assert folders == [dest.parent]  # and the rename itself is made durable
