# SPDX-License-Identifier: GPL-3.0-or-later
"""The known-issue card is as tall as its text and buttons, from its first opening."""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from nadare.core import notices  # noqa: E402

SHORT = "The game may close once."
LONG = (
    "After the 4.0 update the game may close on the login screen. Turn off the Sandbox for "
    "this game, start it once, then turn it on again."
)


@pytest.fixture
def view(qapp):
    from nadare.gui import theme
    from nadare.gui.game_view import GameView

    before = qapp.styleSheet()
    theme.apply_theme(qapp)
    page = GameView()
    page.set_profile("wuwa", {"title": "Wuthering Waves", "backend": "direct-wuwa"})
    page.resize(1200, 800)
    page.show()
    yield page
    page.close()
    page.deleteLater()
    qapp.setStyleSheet(before)


def _open(qapp, view, *texts, link="https://example.invalid", fixed_in=None):
    view.set_known_issues(
        [
            notices.Notice(
                id=str(n), text=t, severity="warn", kinds=("direct-wuwa",), link=link,
                fixed_in=fixed_in,
            )
            for n, t in enumerate(texts)
        ]
    )  # fmt: skip
    qapp.processEvents()
    view.issue_popup.open_card()
    qapp.processEvents()


def _assert_all_fits(view):
    popup = view.issue_popup
    for row in view.known_issue_rows:
        label = row.text_label
        assert label.height() >= label.heightForWidth(label.width())
        bottom = label.geometry().bottom()
        for part in (row.fixed_label, row.link_button):
            if part.isVisible():
                assert part.geometry().top() > bottom, "covers the text above it"
                bottom = part.geometry().bottom()
        assert bottom <= row.height()
        assert row.geometry().bottom() <= popup.height()


@pytest.mark.parametrize("texts", [(SHORT,), (LONG,), (LONG, SHORT, LONG)])
@pytest.mark.parametrize("fixed_in", [None, "9.9"])
def test_the_first_opening_shows_every_line(qapp, view, texts, fixed_in):
    _open(qapp, view, *texts, fixed_in=fixed_in)
    _assert_all_fits(view)


def test_a_second_opening_is_the_same_size(qapp, view):
    _open(qapp, view, LONG)
    first = view.issue_popup.size()
    view.issue_popup.close_card()
    view.issue_popup.open_card()
    qapp.processEvents()
    assert view.issue_popup.size() == first


def test_a_card_measured_before_its_text_was_styled_still_fits(qapp, view):
    """The first measure can be too low; the opening must not reuse it."""
    _open(qapp, view, SHORT)
    popup, label = view.issue_popup, view.known_issue_rows[0].text_label
    popup.layout().heightForWidth(popup.width())  # now remembered by the layout
    popup.close_card()
    label.setText(LONG)
    popup.open_card()
    qapp.processEvents()
    _assert_all_fits(view)
    assert popup.height() >= popup.layout().heightForWidth(popup.width())
