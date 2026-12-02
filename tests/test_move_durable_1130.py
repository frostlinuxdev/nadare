# SPDX-License-Identifier: GPL-3.0-or-later
"""A cross-disk Move flushes the copy before it becomes the game's folder (audit 11-30 P09 F5).

The copy was renamed into place, and the profile saved pointing at it, with its bytes possibly
still only in memory. The read-back check reads the page cache, so it proves nothing about the
disk. After a power cut the copy could hold zeros of the right size, the size-and-time check of
the next start matched, and the good original was deleted.
"""

from __future__ import annotations

from nadare.core import relocate


def test_the_copy_is_flushed_before_it_is_published(tmp_path, monkeypatch):
    monkeypatch.setattr(relocate, "_same_device", lambda a, b: False)
    src = tmp_path / "src"
    (src / "drive_c").mkdir(parents=True)
    (src / "drive_c" / "game.exe").write_bytes(b"MZ" * 1000)
    dst = tmp_path / "dst"
    order: list[str] = []
    real_sync, real_rename = relocate.os.sync, relocate.os.rename
    monkeypatch.setattr(relocate.os, "sync", lambda: order.append("sync") or real_sync())

    def rename(a, b, *rest, **kw):
        if str(b) == str(dst):
            order.append("publish")
        return real_rename(a, b, *rest, **kw)

    monkeypatch.setattr(relocate.os, "rename", rename)
    relocate.move_tree(src, dst)
    assert (dst / "drive_c" / "game.exe").read_bytes() == b"MZ" * 1000
    assert "publish" in order
    assert "sync" in order[: order.index("publish")]
