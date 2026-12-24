# SPDX-License-Identifier: GPL-3.0-or-later
"""Opening a game's Settings with no recorded prefix backup does not touch its folders (#2666)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.core import removal
from nadare.gui.settings_parts.prefix_tools import PrefixToolsMixin


@pytest.mark.parametrize(("backups", "looked"), [(None, 0), ([], 0), (["/games/x.old-1"], 1)])
def test_folders_are_looked_at_only_for_a_recorded_backup(monkeypatch, backups, looked):
    calls = []
    monkeypatch.setattr(removal, "removable_trees", lambda *_a: calls.append(1) or [])
    profile = {"prefix": "/games/x"} | ({} if backups is None else {"prefix_backups": backups})
    page = SimpleNamespace(_config=SimpleNamespace(profiles={"g": profile}))
    assert PrefixToolsMixin._first_deletable_backup(page, "g") is None
    assert len(calls) == looked
