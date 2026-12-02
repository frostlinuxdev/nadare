# SPDX-License-Identifier: GPL-3.0-or-later
"""A game whose update is paused or interrupted is still installed for the order (#2140).

The sidebar already keeps its row bright; the shared order and the library's Installed filter
must agree, or the game drops to the bottom of the sidebar and out of the filter.
"""

from __future__ import annotations

from nadare.core.backends import Status
from nadare.gui.game_order import game_sort_key, is_installed

PAUSED_UPDATE = Status(state="not_installed", data={"incomplete": True, "update_interrupted": True})
PAUSED_INSTALL = Status(state="not_installed", data={"incomplete": True})


def test_a_paused_update_is_installed():
    assert is_installed(PAUSED_UPDATE)


def test_a_paused_first_install_is_not():
    assert not is_installed(PAUSED_INSTALL)


def test_a_paused_update_sorts_with_the_installed_games():
    installed = game_sort_key("b", "B", Status(state="installed"))
    paused = game_sort_key("a", "A", PAUSED_UPDATE)
    absent = game_sort_key("c", "C", Status(state="not_installed"))
    assert paused[0] == installed[0] < absent[0]
