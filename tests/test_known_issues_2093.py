# SPDX-License-Identifier: GPL-3.0-or-later
"""#2093: the game page lists the notices for that game until the index drops them."""

from __future__ import annotations

import pytest

from nadare.core import notices

FEED = "https://idx.example/n.json"


def _items(*rows):
    return notices.parse({"notices": list(rows)}, url=FEED, limit=None)


def _n(nid, **over):
    base = {"id": nid, "text": f"text {nid}", "severity": "info", "kinds": ["direct-endfield"]}
    base.update(over)
    return base


# ---- core ---------------------------------------------------------------------------------
def test_for_kind_keeps_only_notices_naming_that_game():
    items = _items(
        _n("a"),
        _n("b", kinds=["czn"]),
        _n("c", kinds=["czn", "direct-endfield"]),
        _n("everyone", kinds=[]),
    )
    got = [x.id for x in notices.for_kind(items, "0.1.0", "direct-endfield")]
    assert got == ["a", "c"]  # a launcher-wide notice stays banner-only


def test_for_kind_drops_a_notice_once_the_build_reaches_below():
    items = _items(_n("old", below="0.1.0b11"), _n("any"))
    assert [x.id for x in notices.for_kind(items, "0.1.0b10", "direct-endfield")] == ["old", "any"]
    assert [x.id for x in notices.for_kind(items, "0.1.0b11", "direct-endfield")] == ["any"]


def test_for_kind_puts_the_most_severe_first_and_keeps_feed_order_within_one():
    items = _items(
        _n("i1"), _n("w1", severity="warn"), _n("b1", severity="block"), _n("w2", severity="warn")
    )
    got = [x.id for x in notices.for_kind(items, "0.1.0", "direct-endfield")]
    assert got == ["b1", "w1", "w2", "i1"]


def test_for_kind_caps_the_list():
    items = _items(*(_n(f"n{i}") for i in range(9)))
    assert len(notices.for_kind(items, "0.1.0", "direct-endfield")) == notices.MAX_PER_GAME == 5


def test_for_kind_without_a_kind_lists_nothing():
    assert notices.for_kind(_items(_n("a"), _n("x", kinds=[])), "0.1.0", "") == []


# ---- game page ------------------------------------------------------------------------------
pytest.importorskip("PyQt6.QtWidgets")


def _view(qapp, kind="direct-endfield"):
    from nadare.gui.game_view import GameView

    view = GameView()
    view.set_profile("endfield", {"title": "Endfield", "backend": kind})
    return view


def _texts(view):
    return [row.text_label.text() for row in view.known_issue_rows]


def test_the_page_lists_this_games_notices_as_plain_text(qapp):
    view = _view(qapp)
    try:
        view.set_known_issues(
            _items(_n("a", text="<b>Installs</b> fail", severity="warn"), _n("z", kinds=["czn"]))
        )
        assert not view.known_issues_frame.isHidden()
        assert _texts(view) == ["<b>Installs</b> fail"]
        assert view.known_issue_rows[0].text_label.textFormat().name == "PlainText"
    finally:
        view.deleteLater()


def test_the_section_is_hidden_without_a_notice_for_this_game(qapp):
    view = _view(qapp)
    try:
        view.set_known_issues(_items(_n("z", kinds=["czn"]), _n("everyone", kinds=[])))
        assert view.known_issues_frame.isHidden()
        assert view.known_issue_rows == []
    finally:
        view.deleteLater()


def test_switching_games_refilters_the_same_notices(qapp):
    view = _view(qapp)
    try:
        view.set_known_issues(_items(_n("a"), _n("z", kinds=["czn"])))
        assert _texts(view) == ["text a"]
        view.set_profile("czn", {"title": "CZN", "backend": "czn"})
        assert _texts(view) == ["text z"]
    finally:
        view.deleteLater()


def test_a_new_feed_without_the_notice_clears_it(qapp):
    view = _view(qapp)
    try:
        view.set_known_issues(_items(_n("a")))
        view.set_known_issues([])
        assert view.known_issues_frame.isHidden()
        assert view.known_issue_rows == []
    finally:
        view.deleteLater()


def test_a_link_gives_a_learn_more_button_that_opens_it(qapp, monkeypatch):
    view = _view(qapp)
    opened = []
    monkeypatch.setattr(view, "_open_external", opened.append)
    try:
        view.set_known_issues(
            _items(_n("a", link="https://github.com/frostlinuxdev/nadare/issues/1"), _n("b"))
        )
        first, second = view.known_issue_rows
        assert not first.link_button.isHidden()
        assert second.link_button.isHidden()
        first.link_button.click()
        assert opened == ["https://github.com/frostlinuxdev/nadare/issues/1"]
    finally:
        view.deleteLater()


def test_the_list_is_not_part_of_the_news_section(qapp):
    # The news section is hidden for games without a feed and during an operation; the
    # known issues must stay visible then.
    view = _view(qapp)
    try:
        parent = view.known_issues_frame.parentWidget()
        while parent is not None:
            assert parent is not view.news_frame
            parent = parent.parentWidget()
    finally:
        view.deleteLater()


# ---- main window -------------------------------------------------------------------------
def _window(tmp_path, monkeypatch, items, **config_values):
    from nadare.core import updatecheck
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(updatecheck, "check_latest", lambda: None)
    monkeypatch.setattr(notices, "load", lambda *a, **k: list(items))
    config = Config.load(tmp_path / "config.json")
    config.data.update(config_values)
    return MainWindow(config)


def _wait(qapp, predicate, seconds=3.0):
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_the_window_hands_the_feed_to_the_game_page_even_when_dismissed(
    tmp_path, qapp, monkeypatch
):
    items = _items(_n("a", severity="warn"))
    window = _window(tmp_path, monkeypatch, items, dismissed_notices=["a"])
    try:
        window.game.set_profile("endfield", {"title": "Endfield", "backend": "direct-endfield"})
        assert _wait(qapp, lambda: _texts(window.game) == ["text a"])
        assert window.notice_banner.isHidden()  # the banner stays dismissed
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_the_notices_setting_keeps_the_list_empty(tmp_path, qapp, monkeypatch):
    window = _window(tmp_path, monkeypatch, _items(_n("a")), check_notices=False)
    try:
        window.game.set_profile("endfield", {"title": "Endfield", "backend": "direct-endfield"})
        assert not _wait(qapp, lambda: bool(window.game.known_issue_rows), seconds=0.5)
        assert window.game.known_issues_frame.isHidden()
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
