# SPDX-License-Identifier: GPL-3.0-or-later
"""The Flatpak says when a new Nadare is ready, and how to get it."""

from __future__ import annotations

import pytest

from nadare.core import flatpakupdate, sandbox, updatecheck

OLD, NEW = "a" * 64, "b" * 64


@pytest.fixture
def info(tmp_path, monkeypatch):
    path = tmp_path / ".flatpak-info"

    def write(commit=OLD, branch="master", arch="x86_64"):
        path.write_text(
            "[Application]\nname=io.github.frostlinuxdev.Nadare\n\n"
            f"[Instance]\napp-commit={commit}\nbranch={branch}\narch={arch}\n"
        )

    monkeypatch.setattr(sandbox, "FLATPAK_INFO", path)
    write()
    return write


def test_another_build_in_the_repository_is_an_update(info):
    asked = []

    def fetch(url):
        asked.append(url)
        return f"{NEW}\n".encode()

    assert flatpakupdate.ready(fetch)
    assert asked == [
        "https://flatpak.nadare.app/refs/heads/app/io.github.frostlinuxdev.Nadare/x86_64/master"
    ]


def test_the_build_that_runs_is_not_an_update(info):
    assert not flatpakupdate.ready(lambda _url: OLD.encode())


@pytest.mark.parametrize("answer", [b"", b"<html>not found</html>", b"\xff\xfe", b"b" * 63])
def test_an_odd_answer_is_not_an_update(info, answer):
    assert not flatpakupdate.ready(lambda _url: answer)


def test_no_connection_is_not_an_update(info):
    def fetch(_url):
        raise OSError("offline")

    assert not flatpakupdate.ready(fetch)


@pytest.mark.parametrize("change", [{"commit": ""}, {"branch": "stable"}, {"arch": "../../x"}])
def test_a_copy_from_elsewhere_asks_nothing(info, change):
    info(**change)
    assert not flatpakupdate.ready(lambda _url: pytest.fail("asked the repository"))


def test_without_the_info_file_nothing_is_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "FLATPAK_INFO", tmp_path / "missing")
    assert not flatpakupdate.ready(lambda _url: pytest.fail("asked the repository"))


# ---- the window -----------------------------------------------------------------------------
pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402
from test_1247_update_reason import GH, _close, _shown  # noqa: E402


@pytest.fixture
def window(tmp_path, qapp, monkeypatch, info):
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    made = []

    def make(ready=True):
        monkeypatch.setenv("NADARE_MANAGED_UPDATES", "1")
        monkeypatch.setenv("NADARE_FLATPAK", "1")
        monkeypatch.setattr(updatecheck, "check_latest", lambda: GH)
        monkeypatch.setattr(flatpakupdate, "ready", lambda: ready)
        made.append(MainWindow(Config.load(tmp_path / "config.json")))
        return made[-1]

    yield make
    for each in made:
        _close(each, qapp)


def test_the_window_shows_the_sign_and_the_bar(window, qapp):
    w = window()
    assert _shown(w, qapp)
    assert not w.update_button.isHidden()
    assert w.update_banner.action_button.text() == "How to update"
    assert "AppImage" not in w.update_banner.message_label.text()


def test_nothing_shows_before_the_repository_has_it(window, qapp):
    w = window(ready=False)
    assert not _shown(w, qapp)
    assert w.update_button.isHidden()


def test_a_click_gives_the_command_and_stays_off_the_release_page(window, qapp, monkeypatch):
    w = window()
    assert _shown(w, qapp)
    monkeypatch.setattr(w, "_open_update_page", lambda: pytest.fail("opened the release page"))
    seen = []

    def run(box):
        seen.append(box.text() + box.informativeText())
        copy = next(b for b in box.buttons() if "Copy" in b.text())
        copy.click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", run)
    w.update_button.click()
    assert "software store" in seen[0]
    assert "terminal" not in seen[0].lower() and "flatpak update" not in seen[0]
    assert "restart" in seen[0].lower()
    assert QApplication.clipboard().text() == "flatpak update io.github.frostlinuxdev.Nadare"


def test_the_store_is_the_first_choice(window, qapp, monkeypatch):
    w = window()
    assert _shown(w, qapp)
    default = []
    monkeypatch.setattr(
        QMessageBox, "exec", lambda b: default.append(b.defaultButton().text()) or 0
    )
    w.update_button.click()
    assert default == ["Open software store"]


def test_the_sidebar_button_shows_its_whole_text(window, qapp):
    w = window()
    assert _shown(w, qapp)
    w.show()
    qapp.processEvents()
    button = w.update_button
    assert button.text().startswith("Update: v")
    button.setText("Update: v0.1.0b45")
    assert button.sizeHint().width() <= button.width()


def test_the_steps_can_open_the_software_store(window, qapp, monkeypatch):
    from nadare.gui.main_window_parts import selfupdate as part

    w = window()
    assert _shown(w, qapp)
    opened = []
    monkeypatch.setattr(part.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    monkeypatch.setattr(
        QMessageBox,
        "exec",
        lambda box: next(b for b in box.buttons() if "store" in b.text()).click() or 0,
    )
    w.update_button.click()
    assert opened == ["appstream:io.github.frostlinuxdev.Nadare"]


def test_other_package_managers_stay_quiet(tmp_path, qapp, monkeypatch):
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setenv("NADARE_MANAGED_UPDATES", "1")
    monkeypatch.delenv("NADARE_FLATPAK", raising=False)
    monkeypatch.setattr(sandbox, "FLATPAK_INFO", tmp_path / "missing")
    monkeypatch.setattr(updatecheck, "check_latest", lambda: GH)
    w = MainWindow(Config.load(tmp_path / "config.json"))
    try:
        assert not _shown(w, qapp)
    finally:
        _close(w, qapp)
