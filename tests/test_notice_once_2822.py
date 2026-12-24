# SPDX-License-Identifier: GPL-3.0-or-later
"""#2822: a game's notice shows once on its page, and the notice bar's button is "Dismiss"."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from nadare.core import notices, updatecheck  # noqa: E402
from nadare.core.config import Config  # noqa: E402
from nadare.gui.main_window import MainWindow  # noqa: E402


def _items(*rows):
    base = {"severity": "warn", "kinds": ["direct-wuwa"]}
    return notices.parse({"notices": [{**base, **row} for row in rows]},
                         url="https://idx.example/n.json")


@pytest.fixture
def window(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(updatecheck, "check_latest", lambda: None)
    monkeypatch.setattr(notices, "load", lambda *a, **k: [])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("wuwa", backend="direct-wuwa", title="Wuthering Waves")
    window = MainWindow(config)
    qapp.processEvents()
    window.stack.setCurrentWidget(window.library)
    yield window
    window.close()
    window.deleteLater()
    qapp.processEvents()


def _open(window, name="wuwa"):
    window.game.set_profile(name, window.config.profiles[name])
    window.stack.setCurrentWidget(window.game)
    window._sync_notice_banner()


def test_the_bar_leaves_the_page_that_lists_the_notice_and_comes_back(window):
    window._show_notice(_items({"id": "a", "text": "text a"}))
    assert not window.notice_banner.isHidden()
    _open(window)
    assert [r.notice.id for r in window.game.known_issue_rows] == ["a"]
    assert window.notice_banner.isHidden()
    window.stack.setCurrentWidget(window.library)
    window._sync_notice_banner()
    assert not window.notice_banner.isHidden()
    assert not window.config.data.get("dismissed_notices")


def test_a_notice_the_page_has_no_room_for_keeps_the_bar(window, monkeypatch):
    items = _items(*({"id": f"n{i}", "text": f"text {i}"} for i in range(notices.MAX_PER_GAME + 1)))
    monkeypatch.setattr(notices, "pick", lambda *a, **k: items[-1])
    window._show_notice(items)
    _open(window)
    assert items[-1].id not in [r.notice.id for r in window.game.known_issue_rows]
    assert not window.notice_banner.isHidden()


def test_a_dismissed_notice_is_still_a_known_issue(window):
    window._show_notice(_items({"id": "a", "text": "text a"}))
    window.notice_banner.dismiss_button.click()
    assert window.config.data["dismissed_notices"] == ["a"]
    _open(window)
    assert [r.notice.id for r in window.game.known_issue_rows] == ["a"]
    assert window.notice_banner.isHidden()


def test_only_the_notice_bar_says_dismiss(window):
    assert window.notice_banner.dismiss_button.text() == "Dismiss"
    for bar in (window.update_banner, window.graphics_banner, window.found_banner):
        assert bar.dismiss_button.text() == "Later"
