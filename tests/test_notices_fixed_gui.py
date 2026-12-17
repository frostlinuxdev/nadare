# SPDX-License-Identifier: GPL-3.0-or-later
"""A notice with ``fixed_in`` offers the update, in the banner and on the game page.

The offer appears only once the update check has found a release at or past ``fixed_in``;
before that (or under a package manager, where Nadare does not update itself) the notice keeps
its plain "Learn more" link. The game page row also says which release fixes the issue.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from nadare.core import notices, updatecheck  # noqa: E402
from nadare.core.config import Config  # noqa: E402
from nadare.gui.game_view import GameView  # noqa: E402
from nadare.gui.main_window import MainWindow  # noqa: E402

LINK = "https://github.com/frostlinuxdev/nadare/issues/11"


def _n(**over):
    base = {
        "id": "nte-voice",
        "text": "NTE voices are silent.",
        "severity": "warn",
        "kinds": ["direct-nte"],
        "link": LINK,
    }
    base.update(over)
    return notices.parse({"notices": [base]}, url="https://idx.example/n.json")[0]


def _wait(qapp, predicate, seconds=3.0):
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _window(tmp_path, monkeypatch, items, offered=None):
    info = None
    if offered:
        info = updatecheck.UpdateInfo(offered, f"https://forge.example/r/v{offered}", "Nadare")
    monkeypatch.setattr(updatecheck, "check_latest", lambda: info)
    monkeypatch.setattr(updatecheck, "managed_updates", lambda: False)
    monkeypatch.setattr(notices, "load", lambda *a, **k: list(items))
    config = Config.load(tmp_path / "config.json")
    config.profiles["nte"] = {"title": "NTE", "backend": "direct-nte"}
    return MainWindow(config)


def _close(window, qapp):
    window.close()
    window.deleteLater()
    qapp.processEvents()


# ------------------------------------------------------------------ banner
def test_the_banner_offers_the_update_that_fixes_it(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, monkeypatch, [_n(fixed_in="0.1.0b998")], offered="0.1.0b998")
    clicked = []
    monkeypatch.setattr(window, "_on_update_clicked", lambda: clicked.append(True))
    try:
        assert _wait(qapp, lambda: window.notice_banner.action_button.text() == "Update Nadare")
        window.notice_banner.action_button.click()
        assert clicked == [True]
    finally:
        _close(window, qapp)


def test_an_older_release_keeps_learn_more(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, monkeypatch, [_n(fixed_in="0.1.0b999")], offered="0.1.0b998")
    try:
        assert _wait(qapp, lambda: not window.update_banner.isHidden())
        assert _wait(qapp, lambda: not window.notice_banner.isHidden())
        assert window.notice_banner.action_button.text() == "Learn more"
    finally:
        _close(window, qapp)


def test_without_an_update_found_the_banner_keeps_learn_more(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, monkeypatch, [_n(fixed_in="0.1.0b998")])
    try:
        assert _wait(qapp, lambda: not window.notice_banner.isHidden())
        assert window.notice_banner.action_button.text() == "Learn more"
    finally:
        _close(window, qapp)


# ------------------------------------------------------------------ game page
def _page(qapp, items, offered=None):
    view = GameView()
    view.set_profile("nte", {"title": "NTE", "backend": "direct-nte"})
    view.set_known_issues(items)
    view.set_update_offer(offered)
    qapp.processEvents()
    return view


def test_the_row_names_the_release_that_fixes_it(qapp):
    view = _page(qapp, [_n(fixed_in="0.1.0b998")])
    try:
        row = view.known_issue_rows[0]
        assert not row.fixed_label.isHidden()
        assert "0.1.0b998" in row.fixed_label.text()
        assert row.update_button.isHidden()  # no update found yet
    finally:
        view.deleteLater()


def test_the_row_without_fixed_in_has_no_fixed_line(qapp):
    view = _page(qapp, [_n()], offered="0.1.0b998")
    try:
        row = view.known_issue_rows[0]
        assert row.fixed_label.isHidden() and row.update_button.isHidden()
    finally:
        view.deleteLater()


def test_the_row_offers_the_update_and_asks_the_window(qapp):
    view = _page(qapp, [_n(fixed_in="0.1.0b998")], offered="0.1.0b998")
    asked = []
    view.update_requested.connect(lambda: asked.append(True))
    try:
        row = view.known_issue_rows[0]
        assert not row.update_button.isHidden()
        row.update_button.click()
        assert asked == [True]
    finally:
        view.deleteLater()


def test_an_offer_arriving_later_shows_the_button(qapp):
    view = _page(qapp, [_n(fixed_in="0.1.0b998")])
    try:
        view.set_update_offer("0.1.0b998")
        assert not view.known_issue_rows[0].update_button.isHidden()
    finally:
        view.deleteLater()


def test_the_window_passes_the_offer_to_the_game_page(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, monkeypatch, [_n(fixed_in="0.1.0b998")], offered="0.1.0b998")
    clicked = []
    monkeypatch.setattr(window, "_on_update_clicked", lambda: clicked.append(True))
    try:
        window.game.set_profile("nte", {"title": "NTE", "backend": "direct-nte"})
        assert _wait(
            qapp,
            lambda: (
                bool(window.game.known_issue_rows)
                and not window.game.known_issue_rows[0].update_button.isHidden()
            ),
        )
        window.game.known_issue_rows[0].update_button.click()
        assert clicked == [True]
    finally:
        _close(window, qapp)
