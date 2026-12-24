# SPDX-License-Identifier: GPL-3.0-or-later
"""Whose the pictures are is said once in Nadare's own settings."""

from nadare.core.config import Config
from nadare.core.news import CREDIT
from nadare.gui.settings import SettingsPage


def test_nadares_settings_say_whose_the_art_is(qapp, tmp_path) -> None:
    config = Config.load(tmp_path / "config.json")
    config.profiles["one"] = {"backend": "wine", "title": "One"}
    page = SettingsPage()
    try:
        page.load_app_only(config)
        assert page.art_notice.text() == CREDIT
        assert not page.art_notice.isHidden()
        page.load(config, "one")
        assert page.art_notice.isHidden(), "a game's page has it under the news"
    finally:
        page.deleteLater()
        qapp.processEvents()
