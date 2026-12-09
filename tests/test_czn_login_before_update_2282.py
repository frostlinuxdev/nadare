# SPDX-License-Identifier: GPL-3.0-or-later
"""#2282 (Gaming Mode rig): a CZN shortcut launch with no saved login downloaded the game
update (~70 MB) and only then said "No STOVE login is saved".

When no login can exist (none in memory, Remember me off or an empty keyring), Launch now
says so before the updater runs. With a login, the order is unchanged: update, then the
token is minted right before the game starts.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_czn_play_webview2 import play  # noqa: F401 - fixture

from nadare.backends.czn.backend_parts.auth import NOTHING_SAVED_MESSAGE
from nadare.core.backends import BackendError


def _ready(backend, monkeypatch, *, remember: bool, saved: dict | None, unreadable=False):
    monkeypatch.setattr(backend, "_webview2_installed", lambda: True)
    monkeypatch.setattr(backend, "secure_mode_enabled", lambda: False)
    monkeypatch.setattr(backend, "_restore_attempted", False)
    monkeypatch.setattr(backend, "_refresh_token", None)
    monkeypatch.setattr(backend, "_remember_enabled", lambda: remember)
    monkeypatch.setattr(backend, "_store", lambda: SimpleNamespace(secure=True))
    monkeypatch.setattr(backend, "_load_credential_checked", lambda: (saved, unreadable))


def test_an_empty_keyring_is_refused_before_the_update(play, monkeypatch):  # noqa: F811
    backend, seen = play
    _ready(backend, monkeypatch, remember=True, saved=None)
    cleaned: list[bool] = []
    monkeypatch.setattr(backend, "_cleanup_stale_session", lambda: cleaned.append(True))
    with pytest.raises(BackendError) as info:
        backend.launch()
    assert info.value.message == NOTHING_SAVED_MESSAGE
    assert seen == []  # no update check, no download, no token
    assert cleaned == [True]  # a crashed run's session files still go, as before


def test_remember_me_off_and_no_login_is_refused_before_the_update(play, monkeypatch):  # noqa: F811
    """With Remember me off the keyring is never used, even if an old entry is there."""
    backend, seen = play
    _ready(backend, monkeypatch, remember=False, saved={"refresh_token": "old", "member_no": "1"})
    with pytest.raises(BackendError, match="log in first"):
        backend.launch()
    assert seen == []


def test_a_login_already_tried_and_gone_is_refused_before_the_update(play, monkeypatch):  # noqa: F811
    """This process already restored and lost the login (an expired chain): the old path
    refused it after the update too, whatever the keyring still holds."""
    backend, seen = play
    _ready(backend, monkeypatch, remember=True, saved={"refresh_token": "dead", "member_no": "1"})
    monkeypatch.setattr(backend, "_restore_attempted", True)
    with pytest.raises(BackendError):
        backend.launch()
    assert seen == []


def test_a_login_in_memory_still_updates_first_then_mints(play, monkeypatch):  # noqa: F811
    backend, seen = play
    _ready(backend, monkeypatch, remember=True, saved=None)
    monkeypatch.setattr(backend, "_restore_attempted", True)
    monkeypatch.setattr(backend, "_refresh_token", "live")
    assert backend.launch() == 0
    assert seen[:3] == ["update", "mint", "game"]


def test_a_saved_login_still_updates_first_then_mints(play, monkeypatch):  # noqa: F811
    backend, seen = play
    _ready(backend, monkeypatch, remember=True, saved={"refresh_token": "t", "member_no": "1"})
    assert backend.launch() == 0
    assert seen[:3] == ["update", "mint", "game"]


def test_an_unreadable_keyring_keeps_todays_order(play, monkeypatch):  # noqa: F811
    """A locked keyring is not an answer (#2090): the normal path decides, as before."""
    backend, seen = play
    _ready(backend, monkeypatch, remember=True, saved=None, unreadable=True)
    with pytest.raises(BackendError, match="keyring"):
        backend.launch()
    assert seen == ["update"]
