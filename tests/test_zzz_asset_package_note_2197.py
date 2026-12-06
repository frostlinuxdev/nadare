# SPDX-License-Identifier: GPL-3.0-or-later
"""#2197: ZZZ's page says what the game's own first-run download still does.

Nadare installs the game's content packages with it, so on the first sign-in the game only
fetches its newest patch data. It may still ask for a resource package: Full Version keeps
what Nadare installed. With the packages turned off the game downloads them itself, which
without a word from Nadare looks like an unfinished install.
"""

from __future__ import annotations

from nadare.core import backends as core_backends

KIND = "direct-zzz"


def test_the_whole_notice_says_nadare_installs_the_packages_and_which_to_choose():
    notice = core_backends.page_notice(KIND)
    assert notice is not None
    text = notice[0]
    assert "Nadare installs" in text and "story and video packages" in text
    assert "Full Version" in text
    assert "sign-in" in text
    assert "Story and video packages off" in text
    assert notice[1].startswith("https://")


def test_the_installed_line_still_says_it():
    """Once installed only the short line shows, and that is when the game asks."""
    summary = core_backends.page_summary(KIND)
    assert "story and video packages" in summary
    assert "Full Version" in summary and "Nadare" in summary


def test_the_store_entry_carries_the_notice():
    from nadare.core import storecatalog

    game = storecatalog.game_of(KIND)
    assert game is not None
    (entry,) = [e for e in game.entries if e.kind == KIND]
    assert entry.notice is not None and entry.notice == core_backends.page_notice(KIND)
