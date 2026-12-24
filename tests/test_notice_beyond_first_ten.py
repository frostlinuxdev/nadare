# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A notice for this player's game is found wherever it stands in the feed.

The window kept the first ten notices and only then looked which ones are for this player, so
ten notices about other games hid one about a game that is installed.
"""

from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QObject, pyqtSignal

from nadare.core import notices
from nadare.gui.main_window_parts import banners


def test_a_notice_after_ten_others_reaches_the_window(qtbot, monkeypatch):
    rows = [{"id": f"other-{n}", "text": "Other game", "kinds": ["other"]} for n in range(12)]
    rows.append({"id": "mine", "text": "Broken now", "severity": "block", "kinds": ["wine"]})
    monkeypatch.setattr(notices, "feed_url", lambda: "https://example.invalid/notices.json")
    monkeypatch.setattr(notices, "_default_fetch", lambda *a, **k: ({"notices": rows}, {}))
    mixin = next(
        value for value in vars(banners).values()
        if isinstance(value, type) and "_start_notices_check" in vars(value)
    )

    class Window(QObject):
        notices_found = pyqtSignal(object)
        _start_notices_check = mixin._start_notices_check

    window = Window()
    window.config = SimpleNamespace(data={})
    with qtbot.waitSignal(window.notices_found, timeout=5000) as found:
        window._start_notices_check()
    window._notices_timer.stop()
    shown = notices.pick(found.args[0], "1.0", ["wine"], dismissed=[])
    assert shown is not None and shown.id == "mine"
