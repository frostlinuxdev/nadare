# SPDX-License-Identifier: GPL-3.0-or-later
from test_notices_fixed_gui import _close, _n, _wait, _window

from nadare.gui.main_window_parts import banners


def test_notice_retry_after_repeated_failure(tmp_path, qapp, monkeypatch):
    notice = _n(fixed_in="0.1.0b998")
    window = _window(tmp_path, monkeypatch, [notice], offered=notice.fixed_in)
    monkeypatch.setattr(window, "_show_update_failure", lambda message: None)
    monkeypatch.setattr(window._self_update, "can_update", lambda info: True)
    monkeypatch.setattr(banners.QDesktopServices, "openUrl", lambda url: False)
    started = []
    monkeypatch.setattr(window, "_begin_self_update", lambda: started.append(window._update_info))
    banner = window.notice_banner
    try:
        assert _wait(qapp, lambda: banner.action_button.text() == "Update Nadare")
        for count in (1, 2):
            window._on_update_failed("offline")
            assert banner.action_button.text() == "Retry"
            assert "failed" in banner.message_label.text().lower()
            window._show_notice([notice])
            banner.action_button.click()
            assert len(started) == count and started[-1].version == notice.fixed_in
        monkeypatch.setattr(banners, "__version__", notice.fixed_in)
        window._show_notice_banner()
        assert banner.isHidden()
    finally:
        _close(window, qapp)
