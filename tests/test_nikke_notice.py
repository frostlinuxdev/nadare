# SPDX-License-Identifier: GPL-3.0-or-later
"""NIKKE's one line, and the settings that explain the rest."""

from __future__ import annotations

from nadare.core import backends


def test_the_line_says_to_sign_in_in_the_launcher_and_that_it_downloads_the_rest():
    text, url, _label = backends.page_notice("launcher-nikke")
    assert "launcher" in text and "sign in" in text and "downloads the rest" in text
    assert url == "https://nikke-en.com/"


def test_the_option_does_not_say_closing_always_hides_the_launcher():
    option = next(o for o in backends.get("launcher-nikke").options if o.key == "stop_when_hidden")
    assert "only hides" not in option.help and "tray" in option.help


def test_the_way_without_the_launcher_is_a_setting():
    options = {o.key: o for o in backends.get("launcher-nikke").options}
    assert "without the NIKKE launcher" in options["launcherless"].label
