# SPDX-License-Identifier: GPL-3.0-or-later
"""The one-click sign-in window as the app shows it: asked before the first
download, removable from the Disk space card, and offered for removal with the last game
that needs it."""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - exercised only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core import signin_helper
from nadare.core.config import Config
from nadare.gui import signin_offer as offer
from nadare.gui.disk_space_panel import DiskSpacePanel

PUBLISHED = signin_helper.Pin(
    "1", "https://github.com/o/r/releases/download/x/h.tar.gz", "a" * 64, 150 * 1024 * 1024
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def published(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(signin_helper, "PIN", PUBLISHED)
    monkeypatch.setattr(signin_helper, "_answers", {}, raising=False)
    monkeypatch.setattr(signin_helper, "_module_available", lambda: False)
    # nor is the desktop's own web engine, whatever this machine has installed
    monkeypatch.setattr(signin_helper, "system_window", lambda: None)


def _config(tmp_path, *kinds: str) -> Config:
    config = Config.load(tmp_path / "config.json")
    for i, kind in enumerate(kinds):
        config.profiles[f"p{i}"] = {"backend": kind}
    return config


def _fake_install():
    where = signin_helper.install_dir(signin_helper.PIN)
    where.mkdir(parents=True)
    (where / signin_helper.EXECUTABLE).write_bytes(b"x" * 4096)
    (where / signin_helper.MARKER).write_text(signin_helper.PIN.sha256)


# ---- the question before the first sign-in ---------------------------------------------------
def test_only_games_that_need_it_use_the_window():
    assert offer.uses_signin_window("direct-mongil")
    assert not offer.uses_signin_window("direct-bd2")
    assert not offer.uses_signin_window("no-such-kind")


@pytest.mark.parametrize("answer", ["download", "paste"])
def test_the_answer_is_saved_once_a_sign_in_worked(qapp, tmp_path, monkeypatch, answer):
    """#2573: until then it holds for this sign-in only, and no save can write it down."""
    config = _config(tmp_path, "direct-mongil")
    asked = []
    monkeypatch.setattr(offer, "ask_download", lambda parent: asked.append(1) or answer)
    assert offer.confirm_signin(None, config, "p0") is True
    assert signin_helper.CHOICE_KEY not in config.data
    assert signin_helper.wanted(config.data, profile="p0") is (answer == "download")

    offer.signin_ended(config, "p0", ok=True)

    assert Config.load(config.path).data[signin_helper.CHOICE_KEY] == answer  # saved to disk
    assert offer.confirm_signin(None, config, "p0") is True
    assert asked == [1]


@pytest.mark.parametrize("answer", ["download", "paste"])
def test_a_sign_in_that_did_not_work_asks_again(qapp, tmp_path, monkeypatch, answer):
    config = _config(tmp_path, "direct-mongil")
    asked = []
    monkeypatch.setattr(offer, "ask_download", lambda parent: asked.append(1) or answer)
    for _ in range(2):
        assert offer.confirm_signin(None, config, "p0") is True
        offer.signin_ended(config, "p0", ok=False)
        assert signin_helper.CHOICE_KEY not in config.data
        assert not signin_helper.wanted(config.data, profile="p0")
    assert asked == [1, 1]


def test_a_sign_in_that_asked_nothing_changes_no_saved_answer(qapp, tmp_path):
    config = _config(tmp_path, "direct-mongil")
    offer.save_choice(config, "paste")
    offer.signin_ended(config, "p0", ok=False)
    offer.signin_ended(config, "p0", ok=True)
    assert config.data[signin_helper.CHOICE_KEY] == "paste"


def test_one_games_answer_does_not_count_for_another(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path, "direct-mongil", "direct-mongil")
    monkeypatch.setattr(offer, "ask_download", lambda parent: "download")
    assert offer.confirm_signin(None, config, "p0") is True
    assert not signin_helper.wanted(config.data, profile="p1")
    offer.signin_ended(config, "p1", ok=True)
    assert signin_helper.CHOICE_KEY not in config.data


@pytest.mark.parametrize(
    ("handler", "args", "ok"),
    [("_on_succeeded", (0,), True), ("_on_failed", ("no",), False), ("_on_cancelled", (), False)],
)
def test_the_window_reports_how_the_sign_in_ended(monkeypatch, handler, args, ok):
    from types import SimpleNamespace

    from nadare.gui.main_window import MainWindow

    ended = []
    monkeypatch.setattr(offer, "signin_ended", lambda c, p, *, ok: ended.append((p, ok)))
    window = SimpleNamespace(config=None, _closing=True)  # also when the window is closing
    getattr(MainWindow, handler)(window, "p0", "login", *args)
    assert ended == [("p0", ok)]


def test_closing_the_question_does_not_sign_in(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path, "direct-mongil")
    monkeypatch.setattr(offer, "ask_download", lambda parent: None)
    assert offer.confirm_signin(None, config, "p0") is False
    assert signin_helper.CHOICE_KEY not in config.data


def test_other_games_are_never_asked(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path, "direct-bd2")
    monkeypatch.setattr(offer, "ask_download", lambda parent: pytest.fail("asked"))
    assert offer.confirm_signin(None, config, "p0") is True


def test_the_question_names_the_pinned_size_and_the_fallback(qapp):
    text = offer.question()
    assert "150" in text and "MiB" in text and "browser" in text


# ---- removing the last game that needs it ----------------------------------------------------
def test_removing_the_last_mongil_offers_to_remove_the_window(qapp, tmp_path, monkeypatch):
    _fake_install()
    config = _config(tmp_path, "direct-bd2")  # the Mongil profile is already gone
    config.data[signin_helper.CHOICE_KEY] = "download"
    monkeypatch.setattr(offer, "_ask_yes_no", lambda parent, title, text: True)
    assert offer.after_removal(None, config, "direct-mongil") is True
    assert signin_helper.size_on_disk() == 0
    assert signin_helper.CHOICE_KEY not in config.data  # the next sign-in asks again


def test_a_no_keeps_the_window(qapp, tmp_path, monkeypatch):
    _fake_install()
    config = _config(tmp_path)
    monkeypatch.setattr(offer, "_ask_yes_no", lambda parent, title, text: False)
    assert offer.after_removal(None, config, "direct-mongil") is False
    assert signin_helper.size_on_disk() > 0


def test_nothing_is_asked_while_another_game_needs_it(qapp, tmp_path, monkeypatch):
    _fake_install()
    config = _config(tmp_path, "direct-mongil")
    monkeypatch.setattr(offer, "_ask_yes_no", lambda *a: pytest.fail("asked"))
    assert offer.after_removal(None, config, "direct-mongil") is False


def test_nothing_is_asked_when_the_window_was_never_downloaded(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path)
    monkeypatch.setattr(offer, "_ask_yes_no", lambda *a: pytest.fail("asked"))
    assert offer.after_removal(None, config, "direct-mongil") is False


# ---- the Disk space card ---------------------------------------------------------------------
def _wait(qapp, predicate, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_the_card_shows_the_window_with_a_remove_button(qapp, tmp_path, monkeypatch):
    _fake_install()
    config = _config(tmp_path)
    config.data[signin_helper.CHOICE_KEY] = "download"
    panel = DiskSpacePanel()
    panel.load(config)
    panel.refresh()
    assert _wait(qapp, lambda: "KiB" in panel.signin_label.text())
    assert not panel.signin_label.isHidden() and panel.signin_button.isEnabled()
    monkeypatch.setattr(panel, "_ask", lambda title, text: True)
    panel.signin_button.click()
    assert _wait(qapp, lambda: signin_helper.size_on_disk() == 0 and panel.signin_label.isHidden())
    assert signin_helper.CHOICE_KEY not in config.data


def test_the_card_hides_the_row_when_nothing_was_downloaded(qapp, tmp_path):
    panel = DiskSpacePanel()
    panel.load(_config(tmp_path))
    panel.refresh()
    assert _wait(qapp, lambda: panel.report is not None)
    assert panel.signin_label.isHidden() and panel.signin_button.isHidden()


# ---- #2573: a "Use my browser" answer can be changed later -----------------------------------
def test_the_question_says_where_the_answer_can_be_changed(qapp):
    # The question promises a later switch; it has to name a place that offers one.
    assert "Disk space" in offer.question()


def test_the_question_recommends_the_window_over_the_browser(qapp, monkeypatch):
    # The browser way means copying the address the page ends on back into Nadare; the window
    # is one click. The question says so, and Enter picks the window (#2573).
    from PyQt6.QtWidgets import QMessageBox

    seen = {}

    def fake_exec(box):
        seen["buttons"] = [b.text() for b in box.buttons()]
        seen["default"] = box.defaultButton().text()
        seen["text"] = box.text()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert offer.ask_download(None) is None
    assert "Download the window (recommended)" in seen["buttons"]
    assert seen["default"] == "Download the window (recommended)"
    assert "Use my browser" in seen["buttons"]
    text = seen["text"]
    assert "one click" in text
    assert text.index("one click") < text.index("browser")
    assert "copy" in text and "paste" in text  # the extra steps of the browser way


def test_the_card_shows_a_browser_answer_with_a_way_to_the_window(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path, "direct-mongil")
    config.data[signin_helper.CHOICE_KEY] = "paste"
    panel = DiskSpacePanel()
    panel.load(config)
    panel.refresh()
    assert _wait(qapp, lambda: not panel.signin_label.isHidden())
    assert "browser" in panel.signin_label.text()
    assert not panel.signin_button.isHidden() and panel.signin_button.isEnabled()
    monkeypatch.setattr(panel, "_ask", lambda title, text: True)
    panel.signin_button.click()
    assert _wait(qapp, lambda: config.data.get(signin_helper.CHOICE_KEY) == "download")
    assert Config.load(config.path).data[signin_helper.CHOICE_KEY] == "download"  # saved
    assert signin_helper.wanted(config.data)  # the next sign-in downloads the window
    assert signin_helper.size_on_disk() == 0  # nothing is fetched from the Settings page


def test_a_no_keeps_the_browser_answer(qapp, tmp_path, monkeypatch):
    config = _config(tmp_path, "direct-mongil")
    config.data[signin_helper.CHOICE_KEY] = "paste"
    panel = DiskSpacePanel()
    panel.load(config)
    panel.refresh()
    assert _wait(qapp, lambda: not panel.signin_label.isHidden())
    monkeypatch.setattr(panel, "_ask", lambda title, text: False)
    panel.signin_button.click()
    qapp.processEvents()
    assert config.data[signin_helper.CHOICE_KEY] == "paste"


def test_the_card_hides_a_browser_answer_when_no_window_is_published(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(
        signin_helper, "PIN", signin_helper.Pin("", "", "", 0)
    )
    assert not signin_helper.PIN.published
    config = _config(tmp_path, "direct-mongil")
    config.data[signin_helper.CHOICE_KEY] = "paste"
    panel = DiskSpacePanel()
    panel.load(config)
    panel.refresh()
    assert _wait(qapp, lambda: panel.report is not None)
    assert panel.signin_label.isHidden() and panel.signin_button.isHidden()
