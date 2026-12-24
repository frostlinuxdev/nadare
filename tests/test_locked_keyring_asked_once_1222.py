# SPDX-License-Identifier: GPL-3.0-or-later
"""The game page's repeated status check asks to unlock a locked keyring once, not every time.

No test touches a real keyring: the module is a fake and the no-prompt probes are stubbed.
"""

from __future__ import annotations

import json

import pytest
from _backend_helpers import make_context

from nadare.backends import nmlogin
from nadare.backends.czn.backend import CznBackend, _reset_process_state
from nadare.core import sealed
from nadare.core import secrets as core_secrets


class _LockedKeyring:
    """Every read asks to unlock; the answer is "no" until ``unlocked``."""

    def __init__(self) -> None:
        self.asked = 0
        self.unlocked = False
        self.value = json.dumps({"refresh_token": "made-up", "member_no": "1"})

    def get_password(self, _service: str, _account: str) -> str | None:
        if not self.unlocked:
            self.asked += 1
            raise RuntimeError("Failed to unlock the collection!")
        return self.value


@pytest.fixture
def keyring(monkeypatch):
    kr = _LockedKeyring()
    monkeypatch.setattr(core_secrets, "_keyring_module", lambda: kr)
    monkeypatch.setattr(core_secrets, "default_collection_exists", lambda: True)
    monkeypatch.setattr(
        core_secrets, "default_collection_locked", lambda: not kr.unlocked, raising=False
    )
    monkeypatch.setattr(core_secrets, "_unlock_refused", False, raising=False)
    monkeypatch.setattr(sealed, "unseal", lambda *_a: None)
    monkeypatch.setattr(sealed, "seal", lambda *_a: False)
    _reset_process_state()
    yield kr
    _reset_process_state()


def _czn(tmp_path) -> CznBackend:
    return CznBackend(
        make_context(tmp_path, "stove-czn", {"remember_me": True, "prefix": str(tmp_path / "p")})
    )


def test_repeated_status_checks_ask_once(tmp_path, keyring):
    backend = _czn(tmp_path)
    for _ in range(5):
        assert backend._load_credential() is None
    assert keyring.asked == 1


def test_the_login_shows_up_once_the_keyring_is_unlocked(tmp_path, keyring):
    backend = _czn(tmp_path)
    assert backend._load_credential() is None
    keyring.unlocked = True
    assert backend._load_credential() is not None


def test_play_still_asks_after_a_refusal(tmp_path, keyring):
    backend = _czn(tmp_path)
    backend._load_credential()
    assert backend._load_credential_checked() == (None, True)
    assert keyring.asked == 2


def test_a_failure_that_is_not_a_locked_keyring_is_tried_again(tmp_path, keyring, monkeypatch):
    monkeypatch.setattr(core_secrets, "default_collection_locked", lambda: None)
    backend = _czn(tmp_path)
    backend._load_credential()
    backend._load_credential()
    assert keyring.asked == 2


def test_netmarble_status_checks_ask_once_and_play_asks_again(tmp_path, keyring, monkeypatch):
    monkeypatch.setattr(nmlogin, "_CACHE", {})
    monkeypatch.setattr(nmlogin, "_LIVE", {})
    login = object.__new__(nmlogin.NetmarbleLoginMixin)
    login.ctx = make_context(tmp_path, "netmarble-direct", {"remember_me": True})
    for _ in range(4):
        assert login._session_checked(background=True) == (None, True)
    assert keyring.asked == 1
    assert login._session_checked() == (None, True)
    assert keyring.asked == 2


def test_netmarble_does_not_hold_its_lock_while_the_unlock_window_is_open(
    tmp_path, keyring, monkeypatch
):
    monkeypatch.setattr(nmlogin, "_CACHE", {})
    monkeypatch.setattr(nmlogin, "_LIVE", {})
    monkeypatch.setattr(nmlogin, "_WIPES", {})
    login = object.__new__(nmlogin.NetmarbleLoginMixin)
    login.ctx = make_context(tmp_path, "netmarble-direct", {"remember_me": True})
    held = []

    def forgotten_meanwhile(_service, _account):
        held.append(nmlogin._LOCK.locked())
        if not held[-1]:
            nmlogin._note_wipe(login.ctx.name)
        return "{}"

    monkeypatch.setattr(keyring, "get_password", forgotten_meanwhile)
    login._session_checked()
    assert held and not any(held)
    assert nmlogin._CACHE == {}  # forgotten while it was read: not brought back
