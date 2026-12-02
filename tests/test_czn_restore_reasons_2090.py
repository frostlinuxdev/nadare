# SPDX-License-Identifier: GPL-3.0-or-later
# ruff: noqa: F811 - tests take the fixtures imported below as arguments
"""CZN launch without a usable login says why, and a locked keyring is read again (#2090).

The first restore of a process used to turn a keyring error (locked, Secret Service not
running, D-Bus unreachable) into "no saved login" and never read again, so every Launch
and Retry showed the generic "log in first" text until Nadare restarted.
"""

from __future__ import annotations

import pytest
from _czn_test_helpers import (  # noqa: F401 - pytest fixtures, found by name
    SENTINEL,
    _auth_runner,
    _cred_backend,
    _reset_czn_process_state,
    fake_keyring,
    make_backend_context,
)

from nadare.backends.czn import backend as czn_backend
from nadare.core import secrets as core_secrets
from nadare.core.backends import BackendError

GENERIC = "log in first, or turn on 'Remember me on this device'"


def _seed(make_backend_context, tmp_path) -> None:
    seeded = _cred_backend(make_backend_context, tmp_path, remember=True)
    seeded._save_credential(SENTINEL, "42")
    czn_backend._reset_process_state()


def _locked_until(monkeypatch, unlocked: dict) -> dict:
    """SecretStore.get raises until ``unlocked['now']`` is True; counts reads."""
    orig = core_secrets.SecretStore.get
    reads = {"n": 0}

    def get(self, profile):
        reads["n"] += 1
        if not unlocked["now"]:
            raise core_secrets.SecretStoreError("locked")
        return orig(self, profile)

    monkeypatch.setattr(core_secrets.SecretStore, "get", get)
    return reads


def _login_error(backend) -> BackendError:
    with pytest.raises(BackendError) as info:
        backend._raise_login_required()
    return info.value


class TestLockedKeyring:
    def test_locked_keyring_says_so(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        _locked_until(monkeypatch, {"now": False})
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        calls: list[list[str]] = []
        monkeypatch.setattr(backend, "_run_module", _auth_runner(calls))

        assert backend.restore() is False
        err = _login_error(backend)
        assert "keyring" in str(err).lower()
        assert "launch again" in str(err).lower()
        assert str(err) != GENERIC
        assert calls == []  # no network call without a token

    def test_unlocking_between_launches_restores_without_restart(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        unlocked = {"now": False}
        _locked_until(monkeypatch, unlocked)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        calls: list[list[str]] = []
        monkeypatch.setattr(
            backend,
            "_run_module",
            _auth_runner(calls, {"refresh_token": "rotated", "member_no": "42"}),
        )

        assert backend.restore() is False
        assert backend._restore_attempted is False  # the next Launch tries again
        unlocked["now"] = True
        assert backend.restore() is True
        assert len(calls) == 1

    def test_a_later_definite_answer_is_still_read_once(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        """After the keyring answers, restore keeps its once-per-process rule."""
        _seed(make_backend_context, tmp_path)
        unlocked = {"now": True}
        reads = _locked_until(monkeypatch, unlocked)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        calls: list[list[str]] = []
        monkeypatch.setattr(
            backend,
            "_run_module",
            _auth_runner(calls, {"refresh_token": "rotated", "member_no": "42"}),
        )
        assert backend.restore() is True
        after_first = reads["n"]
        assert backend.restore() is True
        assert reads["n"] == after_first
        assert len(calls) == 1


class TestNothingSaved:
    def test_remember_on_but_nothing_saved_asks_for_one_login(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([]))
        assert backend.restore() is False
        assert backend._restore_attempted is True
        msg = str(_login_error(backend))
        assert msg != GENERIC
        assert "no stove login is saved" in msg.lower()
        assert "log in" in msg.lower()

    def test_remember_on_without_a_keyring_says_the_login_cannot_be_kept(
        self, make_backend_context, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(core_secrets, "_keyring_module", lambda: None)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([]))
        assert backend.restore() is False
        msg = str(_login_error(backend)).lower()
        assert "keyring" in msg
        assert "log in" in msg
        assert "until nadare closes" in msg

    def test_remember_off_keeps_the_existing_text(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        backend = _cred_backend(make_backend_context, tmp_path, remember=False)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([]))
        assert backend.restore() is False
        assert str(_login_error(backend)) == GENERIC

    def test_codes_from_the_auth_worker_still_win(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([], None, code=4))
        assert backend.restore() is False
        assert "no internet connection" in str(_login_error(backend))




class TestFailedRefresh:
    def test_maintenance_says_maintenance(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([], None, code=7))
        assert backend.restore() is False
        msg = str(_login_error(backend)).lower()
        assert "maintenance" in msg
        assert "log in" not in msg

    def test_an_unexpected_stove_error_shows_its_text(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([], None, code=2))
        assert backend.restore() is False
        backend._last_auth_error = "gc/check failed code=500123 msg=x"  # the worker's event
        msg = str(_login_error(backend))
        assert "code=500123" in msg
        assert msg != GENERIC

    @pytest.mark.parametrize("code", [2, 4, 7])
    def test_the_next_launch_tries_again_after_a_passing_failure(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch, code
    ):
        """Maintenance, no network or an odd STOVE error must not leave the profile
        logged out until Nadare restarts: the next Launch uses the saved login."""
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        calls: list[list[str]] = []
        monkeypatch.setattr(backend, "_run_module", _auth_runner(calls, None, code=code))
        assert backend.restore() is False
        assert backend._restore_attempted is False
        monkeypatch.setattr(
            backend,
            "_run_module",
            _auth_runner(calls, {"refresh_token": "rotated", "member_no": "42"}),
        )
        assert backend.restore() is True
        assert len(calls) == 2

    def test_a_dead_login_is_not_tried_again(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch
    ):
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        calls: list[list[str]] = []
        monkeypatch.setattr(backend, "_run_module", _auth_runner(calls, None, code=3))
        assert backend.restore() is False
        assert backend.restore() is False
        assert len(calls) == 1
        assert "expired" in str(_login_error(backend))


class TestUnknownWorkerCode:
    @pytest.mark.parametrize("code", [1, 9])
    def test_another_code_is_not_called_nothing_saved(
        self, make_backend_context, tmp_path, fake_keyring, monkeypatch, code
    ):
        """A saved login whose refresh failed with an unlisted code names the failure."""
        _seed(make_backend_context, tmp_path)
        backend = _cred_backend(make_backend_context, tmp_path, remember=True)
        monkeypatch.setattr(backend, "_run_module", _auth_runner([], None, code=code))
        assert backend.restore() is False
        msg = str(_login_error(backend))
        assert msg != GENERIC
        assert "no stove login is saved" not in msg.lower()
        assert f"exit {code}" in msg
