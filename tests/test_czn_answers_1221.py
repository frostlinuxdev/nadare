# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""CZN: odd answers and short network gaps from the sign-in and update servers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.backends.czn import auth, update


@pytest.mark.parametrize("answer", [[], "maintenance", 5, None])
def test_a_manifest_that_is_no_object_is_refused_plainly(monkeypatch, tmp_path, capsys, answer):
    game = tmp_path / "game"
    game.mkdir()
    monkeypatch.setattr(update, "GAME_DIR", game)
    monkeypatch.setattr(update, "resolve_latest", lambda _inst: (5, "test"))
    monkeypatch.setattr(update, "fetch_manifest", lambda _version: answer)
    assert update.main(["check"]) == 2
    assert "manifest rejected" in capsys.readouterr().out


class _Session:
    """Answers in order; an exception in the list is raised instead."""

    def __init__(self, answers):
        self.headers = {}
        self.answers = list(answers)

    def post(self, *_a, **_k):
        return self._next()

    get = post

    def _next(self):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(status_code=200, headers={}, json=lambda: answer)


def _sign_in(monkeypatch, tmp_path, polls):
    monkeypatch.setattr(auth, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(auth, "STATE_FILE", tmp_path / "state" / "czn_auth.json")
    monkeypatch.delenv("CZN_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("CZN_CREDENTIAL_IN", raising=False)
    monkeypatch.setenv("CZN_CREDENTIAL_OUT", str(tmp_path / "cred.json"))
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)
    session = _Session(
        [
            {"code": 0, "value": {"session": "s", "url": "https://stove.example/qr"}},
            *polls,
            {"code": 0, "value": {"access_token": "A", "refresh_token": "R"}},
        ]
    )
    monkeypatch.setattr(auth, "creq", SimpleNamespace(Session=lambda *a, **k: session))
    stove = auth.StoveAuth({})
    stove.login_qr(timeout_s=30, png_path=tmp_path / "qr.png")
    return stove


def test_a_short_network_gap_does_not_end_the_wait_for_the_scan(monkeypatch, tmp_path):
    gone = auth.RequestException("connection reset")
    waiting = {"code": 0, "value": {"status": "ongoing"}}
    done = {"code": 0, "value": {"status": "success"}}
    stove = _sign_in(monkeypatch, tmp_path, [waiting, gone, gone, waiting, gone, done])
    assert stove.launcher_refresh == "R"


def test_a_lasting_network_failure_still_ends_the_wait(monkeypatch, tmp_path):
    gone = auth.RequestException("connection reset")
    with pytest.raises(auth.RequestException):
        _sign_in(monkeypatch, tmp_path, [gone] * 5)
