# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""capture_active_window keeps reading until XWayland hands over a current frame."""

from __future__ import annotations

import ctypes

import pytest

from nadare.core import x11capture, x11windows


class _FakeLib:
    """The libX11 calls capture_active_window makes outside _read and _active_window."""

    def XOpenDisplay(self, _name):  # noqa: N802 - libX11 name
        return 1

    def XSetErrorHandler(self, _handler):  # noqa: N802
        return None

    def XCloseDisplay(self, _display):  # noqa: N802
        return 0

    def XGetWindowAttributes(self, _display, _window, ref):  # noqa: N802
        attributes = ctypes.cast(ref, ctypes.POINTER(x11windows._XWindowAttributes)).contents
        attributes.width, attributes.height = 640, 360
        attributes.map_state = x11capture._IS_VIEWABLE
        return 1


def _frame(tag: bytes) -> x11capture.Frame:
    return x11capture.Frame(640, 360, 640 * 4, tag)


@pytest.fixture
def reads(monkeypatch):
    """Feed capture_active_window a sequence of reads; returns the list of reads made."""
    made: list[bytes] = []

    def install(*sequence: bytes | None) -> list[bytes]:
        frames = iter(sequence)

        def fake_read(*_args):
            tag = next(frames, sequence[-1])
            made.append(tag)
            return None if tag is None else _frame(tag)

        monkeypatch.setattr(x11capture, "_read", fake_read)
        return made

    monkeypatch.setattr(x11capture, "_library", _FakeLib)
    monkeypatch.setattr(x11capture, "_active_window", lambda _lib, _display: 0x3600001)
    monkeypatch.setattr(x11capture, "SETTLE_STEP", 0)
    return install


def test_a_stale_first_read_is_replaced_by_the_first_changed_one(reads):
    made = reads(b"old", b"old", b"new", b"newer")
    frame = x11capture.capture_active_window()
    assert frame is not None and frame.data == b"new"
    assert made == [b"old", b"old", b"new"]


def test_a_still_picture_gives_the_first_read_after_the_limit(reads, monkeypatch):
    monkeypatch.setattr(x11capture, "SETTLE_LIMIT", 0.02)
    made = reads(b"same")
    frame = x11capture.capture_active_window()
    assert frame is not None and frame.data == b"same"
    assert len(made) > 1


def test_a_failed_later_read_keeps_the_first_frame(reads):
    reads(b"first", None)
    frame = x11capture.capture_active_window()
    assert frame is not None and frame.data == b"first"


def test_a_failed_first_read_gives_none(reads):
    made = reads(None)
    assert x11capture.capture_active_window() is None
    assert made == [None]
