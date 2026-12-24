# SPDX-License-Identifier: GPL-3.0-or-later
"""#2197: ZZZ's page says which resource package to choose when the game asks.

Nadare installs the game's content packages with it, so on the first sign-in the game only
fetches its newest patch data. It may still ask for a resource package: Full Version keeps
what Nadare installed.
"""

from __future__ import annotations

from nadare.core import backends as core_backends


def test_the_line_says_which_package_to_choose():
    notice = core_backends.page_notice("direct-zzz")
    assert notice is not None
    assert "resource package" in notice[0] and "Full Version" in notice[0]
    assert notice[1].startswith("https://")


def test_the_store_entry_carries_the_notice():
    from nadare.core import storecatalog

    game = storecatalog.game_of("direct-zzz")
    assert game is not None
    (entry,) = [e for e in game.entries if e.kind == "direct-zzz"]
    assert entry.notice is not None and entry.notice == core_backends.page_notice("direct-zzz")
