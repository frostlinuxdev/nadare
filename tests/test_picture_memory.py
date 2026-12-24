# SPDX-License-Identifier: GPL-3.0-or-later
"""Pictures of pages seen earlier do not pile up in memory."""

from __future__ import annotations

import subprocess
import sys

import pytest

pytest.importorskip("PyQt6.QtGui")

from PyQt6.QtGui import QColor, QImage  # noqa: E402

from nadare.gui.images import ImageLoader  # noqa: E402

MB = 1024 * 1024


@pytest.fixture
def pictures(tmp_path):
    made = []
    for number in range(4):
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(QColor(40 * number, 0, 0))
        path = tmp_path / f"{number}.png"
        image.save(str(path))
        made.append(str(path))
    return made


def _show(loader, path, size=512):
    loader.request(path, size, size, lambda _pixmap: None)  # 512 x 512 = 1 MB
    loader.wait()


def _held(loader, pictures):
    return [n for n, path in enumerate(pictures) if any(key[0] == path for key in loader._cache)]


def test_the_oldest_pictures_go_when_the_size_is_reached(qapp, pictures):
    loader = ImageLoader(max_bytes=2 * MB)
    for path in pictures[:3]:
        _show(loader, path)
    assert _held(loader, pictures) == [1, 2]


def test_a_picture_shown_again_counts_as_new(qapp, pictures):
    loader = ImageLoader(max_bytes=2 * MB)
    for number in (0, 1, 0, 2):
        _show(loader, pictures[number])
    assert _held(loader, pictures) == [0, 2]


def test_one_picture_larger_than_the_limit_is_kept(qapp, pictures):
    loader = ImageLoader(max_bytes=MB)
    _show(loader, pictures[0])
    _show(loader, pictures[1], 1024)
    assert _held(loader, pictures) == [1]


def test_the_number_of_pictures_is_still_limited(qapp, pictures):
    loader = ImageLoader(capacity=2)
    for path in pictures:
        _show(loader, path)
    assert _held(loader, pictures) == [2, 3]


@pytest.mark.skipif(sys.platform != "linux", reason="glibc setting")
def test_large_blocks_are_still_mapped_on_their_own_after_one_was_freed():
    """Freeing a large block raises glibc's limit, unless it was set."""
    code = """
import ctypes
libc = ctypes.CDLL(None)
if not hasattr(libc, "mallinfo2"):
    print("skip"); raise SystemExit
names = "arena ordblks smblks hblks hblkhd usmblks fsmblks uordblks fordblks keepcost"
class Info(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in names.split()]
libc.mallinfo2.restype = Info
libc.malloc.restype = ctypes.c_void_p
libc.free.argtypes = [ctypes.c_void_p]
from nadare.gui.memory import return_large_blocks
assert return_large_blocks()
libc.free(libc.malloc(ctypes.c_size_t(20 << 20)))
before = libc.mallinfo2().hblkhd
block = libc.malloc(ctypes.c_size_t(8 << 20))
print("mapped" if libc.mallinfo2().hblkhd - before >= 8 << 20 else "heap")
"""
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    if run.stdout.strip() == "skip":
        pytest.skip("this C library reports no mapped memory")
    assert run.stdout.strip() == "mapped", run.stderr


def test_a_c_library_without_the_setting_is_fine(monkeypatch):
    from nadare.gui import memory

    monkeypatch.setattr(memory.ctypes, "CDLL", lambda _name: object())
    assert memory.return_large_blocks() is False


def test_the_window_starts_with_the_setting():
    import inspect

    from nadare import gui

    source = inspect.getsource(gui)
    assert source.index("return_large_blocks()") < source.index('QApplication(["nadare"])')
