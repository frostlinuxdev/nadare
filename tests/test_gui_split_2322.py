# SPDX-License-Identifier: GPL-3.0-or-later
"""Compatibility and window-local state for #2322."""


def test_game_widget_imports(qtbot):
    from nadare.gui import game_view
    from nadare.gui.game_view_parts import widgets

    for name in ("HeroCard", "BannerStrip", "_BannerCard", "_NotifyLabel", "breakable"):
        assert getattr(game_view, name) is getattr(widgets, name)
    label = game_view._NotifyLabel()
    qtbot.addWidget(label)
    label.setText("a" * 100)
    assert "\u200b" in label.text()


def test_automatic_update_state_belongs_to_one_window():
    from nadare.gui.main_window_parts.autoupdate import AutoUpdateMixin

    first, second = AutoUpdateMixin(), AutoUpdateMixin()
    first._auto_updating().add("game")
    assert first._automatic.updating == {"game"}
    assert not second._auto_updating()
    assert first._auto_paused() is first._automatic.paused
    assert first._auto_update_held_until() is first._automatic.held_until
    assert first._auto_predownloading() is first._automatic.predownloading
    assert first._auto_predownload_paused() is first._automatic.predownload_paused
