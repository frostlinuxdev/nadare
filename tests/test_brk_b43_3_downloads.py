# SPDX-License-Identifier: GPL-3.0-or-later

from test_downloads_updates import _status, window  # noqa: F401
from test_downloads_window import no_real_art  # noqa: F401


def test_success_clears_stale_offer_before_status_returns(window, monkeypatch):  # noqa: F811
    window._on_result("a", "status", _status())
    window.show_downloads()
    row = window.downloads.row("a")
    assert row
    row.update_btn.click()
    worker = window.controller._workers["a"]
    monkeypatch.setattr(window, "_start", lambda *args, **kw: True)
    monkeypatch.setattr(window, "_notify_finished", lambda *args: None)
    window.controller._on_succeeded("a", "update", 0, worker)
    assert window.downloads.row_profiles() == []
    assert window.downloads_button.text() == "Downloads"
    assert not window._snapshot("a")["status"].data.get("update_available")


def test_odd_versions_invalid_size_and_stale_click(window, monkeypatch):  # noqa: F811
    window.config.profiles["a"]["title"] = '雪 "Ana\'s" %command%'
    window._snapshot("a")["status"] = _status(latest_version="秋", update_download_bytes=True)
    window._snapshot("b")["status"] = _status(incomplete=True)
    window.show_downloads()
    # An unfinished install is listed with Resume, never offered as an Update (#2570).
    assert window.downloads.row_profiles() == ["a", "b"]
    assert window.downloads.row("b").update_btn.text() == "Resume"
    row = window.downloads.row("a")
    assert row.title_label.text() == '雪 "Ana\'s" %command%'
    assert row.status_label.text() == "2.0 → 秋"
    actions = []
    monkeypatch.setattr(window, "_on_game_action", lambda *args: actions.append(args))
    window._snapshot("a")["status"].running = True
    row.update_btn.click()
    assert not actions


def test_update_all_rechecks_after_each_confirmation(window, monkeypatch):  # noqa: F811
    for name in "abc":
        window._snapshot(name)["status"] = _status()
    window.show_downloads()
    assert window.downloads.row_profiles() == list("abc")

    def confirm(name, operation):
        window._snapshot("c")["status"].data["launcher_open"] = True
        return name != "a"

    monkeypatch.setattr(window, "_confirm_action", confirm)
    window.downloads.update_all_btn.click()
    overview = window.controller.install_overview()
    assert overview.running == [("b", "update")]
    assert not overview.waiting
    assert window.downloads.row("a").update_btn.isVisibleTo(window.downloads)


def test_other_flatpak_launcher_blocks_update(window):  # noqa: F811
    from types import SimpleNamespace

    from nadare.gui.workers import BackendWorker

    worker = BackendWorker(window.config, "a", "status")
    worker.result.connect(lambda status: window._on_result("a", "status", status))
    backend = SimpleNamespace(
        status=_status, launcher_open=lambda: False, _running_elsewhere=lambda: True
    )
    worker._dispatch(backend)
    window.show_downloads()
    row = window.downloads.row("a")
    assert row and "launcher" in row.status_label.text().lower()
    assert not row.update_btn.isVisibleTo(row)
