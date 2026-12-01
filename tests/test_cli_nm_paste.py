# SPDX-License-Identifier: GPL-3.0-or-later
"""``nadare login`` for a paste-back sign-in: print the link, read the pasted address."""

from __future__ import annotations

import io

from nadare import app, login_paste
from nadare.core.backends import GameBackend
from nadare.core.events import Event

URL = "https://members.netmarble.com/auth?clientId=x"


def test_the_cli_always_prints_the_sign_in_link_and_asks_for_the_paste(capsys):
    printer = app._make_printer()
    printer(
        Event("status", "Sign in, then paste.", data={"login_url": URL, "netmarble_paste": True})
    )
    out = capsys.readouterr().out
    assert URL in out and "press enter" in out.lower()


def test_the_cli_feeds_pasted_lines_until_one_is_taken():
    answers = iter(["Not that page.", None])
    got: list[tuple[str, str]] = []

    class Backend(GameBackend):
        @staticmethod
        def submit_login_paste(profile, text):
            got.append((profile, text))
            return next(answers)

    out = io.StringIO()
    login_paste.feed(Backend, "m", io.StringIO("\n  bad  \ngood\nextra\n"), out)
    assert got == [("m", "bad"), ("m", "good")]
    assert "Not that page." in out.getvalue()


def test_a_backend_without_paste_sign_in_gets_no_reader():
    assert not login_paste.takes_paste(GameBackend)
    from nadare.backends import direct

    assert login_paste.takes_paste(direct.MongilBackend)
