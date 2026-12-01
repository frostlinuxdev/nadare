# SPDX-License-Identifier: GPL-3.0-or-later
"""The Netmarble paste box: Mongil's sign-in ends on a page whose address the user pastes."""

from __future__ import annotations

import pytest
from _backend_helpers import make_jwt
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QDesktopServices, QGuiApplication
from PyQt6.QtWidgets import QMessageBox

from nadare.backends import nmlogin
from nadare.core import backends as core_backends
from nadare.core import netmarble
from nadare.core.config import Config
from nadare.core.events import Event
from nadare.gui import nm_paste
from nadare.gui.main_window import MainWindow
from nadare.gui.nm_paste import NetmarblePasteDialog

URL = "https://members.netmarble.com/auth?clientId=x&redirectUrl=y"
LANDED = "https://sgimage.netmarble.com/favicon/x.png?state=abc&accessToken=e.y.z"


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    return opened


def test_a_bad_paste_is_explained_and_a_good_one_closes_the_box(qtbot):
    answers = iter(["That address is from a different sign-in.", None])
    sent: list[str] = []

    def submit(text: str) -> str | None:
        sent.append(text)
        return next(answers)

    dialog = NetmarblePasteDialog(URL, submit)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.paste.setText("https://sgimage.netmarble.com/x?state=old")
    dialog.submit.click()
    assert dialog.isVisible() and not dialog.error.isHidden()
    assert "different sign-in" in dialog.error.text()
    dialog.paste.setText(f"  {LANDED}  ")
    dialog.submit.click()
    assert sent[-1] == LANDED
    assert dialog.result() == NetmarblePasteDialog.DialogCode.Accepted


def test_an_empty_paste_is_not_sent(qtbot):
    sent: list[str] = []
    dialog = NetmarblePasteDialog(URL, lambda text: sent.append(text))
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.submit.click()
    assert sent == [] and not dialog.error.isHidden()


def test_paste_button_and_reopen_link(qtbot, _no_browser):
    dialog = NetmarblePasteDialog(URL, lambda text: None)
    qtbot.addWidget(dialog)
    dialog.show()
    QGuiApplication.clipboard().setText(LANDED)
    dialog.paste_button.click()
    assert dialog.paste.text() == LANDED
    dialog.open_button.click()
    assert _no_browser == [URL]
    dialog.copy_button.click()
    assert QGuiApplication.clipboard().text() == URL


def test_the_box_never_shows_the_pasted_token_in_its_error(qtbot):
    token = make_jwt("SECRET")
    inbox = nmlogin._PasteInbox("STATEstate123456")  # the real check the login runs
    dialog = NetmarblePasteDialog(URL, inbox.offer)
    qtbot.addWidget(dialog)
    dialog.show()
    for text in (
        f"{netmarble.PASTE_LANDING}?state=otherSTATE123456&accessToken={token}",
        f"{netmarble.PASTE_LANDING}?state=STATEstate123456&accessToken={token}&accessToken=x",
        token,
    ):
        dialog.paste.setText(text)
        dialog.submit.click()
        assert dialog.isVisible() and dialog.error.text()
        assert token not in dialog.error.text() and "eyJ" not in dialog.error.text()


def test_return_in_the_paste_field_submits_once(qtbot):
    sent: list[str] = []
    dialog = NetmarblePasteDialog(URL, lambda text: sent.append(text) or "Not that one.")
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.paste.setText(LANDED)
    qtbot.keyClick(dialog.paste, Qt.Key.Key_Return)
    assert sent == [LANDED]


def test_an_accepted_paste_does_not_stay_in_the_box(qtbot):
    dialog = NetmarblePasteDialog(URL, lambda text: None)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.paste.setText(LANDED)
    dialog.submit.click()
    assert dialog.paste.text() == ""


def test_the_default_backend_refuses_a_paste():
    assert core_backends.GameBackend.submit_login_paste("p", LANDED)


# ---- wiring in the main window ---------------------------------------------
@pytest.fixture
def window(tmp_path, qtbot, monkeypatch):
    config = Config.load(tmp_path / "config.json")
    config.data.update(check_updates=False, check_notices=False)
    config.add_profile("m", backend="direct-mongil", title="Mongil")
    window = MainWindow(config)
    qtbot.addWidget(window)
    monkeypatch.setattr(window.controller, "start", lambda *a, **k: True)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: None)
    window.show()
    window.open_game("m")
    yield window
    window.hide()


def ask_event() -> Event:
    return Event("status", "paste it", data={"login_url": URL, "netmarble_paste": True})


def test_the_login_opens_the_paste_box_once(window, monkeypatch):
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(nmlogin, "submit_paste", lambda p, t: sent.append((p, t)) or None)
    assert core_backends.get("direct-mongil").submit_login_paste is not (
        core_backends.GameBackend.submit_login_paste
    )
    window._on_busy("m", "login", True)
    window._on_event("m", ask_event())
    dialog = window._nm_paste.get("m")
    assert isinstance(dialog, NetmarblePasteDialog) and dialog.isVisible()
    assert dialog.url_field.text() == URL
    window._on_event("m", ask_event())  # a repeat does not open a second box
    assert window._nm_paste["m"] is dialog
    dialog.paste.setText(LANDED)
    dialog.submit.click()
    assert sent == [("m", LANDED)] and "m" not in window._nm_paste


def test_the_box_closes_when_the_login_ends_without_cancelling_it(window, monkeypatch, qtbot):
    cancelled: list[str] = []
    monkeypatch.setattr(window.controller, "cancel", cancelled.append)
    window._on_busy("m", "login", True)
    window._on_event("m", ask_event())
    dialog = window._nm_paste["m"]
    window._on_busy("m", "login", False)  # e.g. the login timed out
    assert "m" not in window._nm_paste and not dialog.isVisible()
    assert cancelled == []


def test_a_finished_box_is_deleted(window, monkeypatch, qtbot):
    monkeypatch.setattr(window.controller, "cancel", lambda p: None)
    for close in ("accept", "reject"):
        window._on_busy("m", "login", True)
        window._on_event("m", ask_event())
        dialog = window._nm_paste["m"]
        with qtbot.waitSignal(dialog.destroyed, timeout=2000):
            getattr(dialog, close)()
        window._on_busy("m", "login", False)


def test_closing_the_window_closes_the_paste_box(window, monkeypatch):
    monkeypatch.setattr(window, "_confirm_close", lambda: True)
    window._on_busy("m", "login", True)
    window._on_event("m", ask_event())
    dialog = window._nm_paste["m"]
    window.close()
    assert not dialog.isVisible() and window._nm_paste == {}


def test_a_profile_with_an_unknown_backend_does_not_break_the_window(window):
    window.config.profiles["m"]["backend"] = "no-such-backend"
    window._on_busy("m", "login", True)
    window._on_event("m", ask_event())  # must not raise
    assert "m" not in window._nm_paste


def test_closing_the_paste_box_cancels_the_login(window, monkeypatch):
    cancelled: list[str] = []
    monkeypatch.setattr(window.controller, "cancel", cancelled.append)
    window._on_busy("m", "login", True)
    window._on_event("m", ask_event())
    window._nm_paste["m"].cancel_button.click()
    assert cancelled == ["m"] and "m" not in window._nm_paste


def test_the_paste_box_is_only_for_a_running_login(window):
    window._on_event("m", ask_event())  # no login running (a stale event)
    assert "m" not in window._nm_paste


def test_the_dialog_module_is_public_safe():
    # The box must not hold anything that reads like protocol notes.
    text = open(nm_paste.__file__, encoding="utf-8").read().lower()
    assert "accesstoken" not in text and "redirectparams" not in text
