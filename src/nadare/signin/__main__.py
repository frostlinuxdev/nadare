# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The one-click sign-in window. See :mod:`nadare.signin` for the protocol.

Nothing is written to disk: the web profile is off the record, and the token only ever leaves
through the one result line on stdout.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from PyQt6.QtCore import QFile, QIODevice, QObject, QTimer, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from ..core import netmarble
from . import bridge, loopback

#: Give up after this long, like the paste-back sign-in does.
TIMEOUT_MS = 15 * 60 * 1000
TITLE = "Nadare: sign in"


class _Channel(QObject):
    message = pyqtSignal(str)

    @pyqtSlot(str)
    def send(self, raw: str) -> None:
        self.message.emit(raw)


class _Relay(QObject):
    got = pyqtSignal(str)


class _Page(QWebEnginePage):
    landed = pyqtSignal(str)

    def __init__(self, profile: QWebEngineProfile, state: str, parent: Any = None) -> None:
        super().__init__(profile, parent)
        self._state = state

    def acceptNavigationRequest(self, url: QUrl, kind: Any, main: bool) -> bool:  # noqa: N802
        text = url.toString()
        if not bridge.allowed_scheme(text):
            return False  # nm*:// deep links and anything else the page has no business opening
        if not main:
            return True  # only the window's own page can land the sign-in
        token = bridge.landing_token(text, self._state)
        if token is not None:
            self.landed.emit(token)
            return False
        return True

    def javaScriptConsoleMessage(self, *args: Any) -> None:  # noqa: N802
        pass  # the page logs sign-in details; keep them out of Nadare's log


def _profile(app: QApplication) -> QWebEngineProfile:
    profile = QWebEngineProfile(app)  # no storage name: off the record, nothing on disk
    source = QFile(":/qtwebchannel/qwebchannel.js")
    if not source.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("the web engine has no qwebchannel.js")
    script = QWebEngineScript()
    script.setName("nadare-ipc")
    script.setSourceCode(bytes(source.readAll()).decode() + bridge.shim(bridge.QT_CONNECT))
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(False)
    profile.scripts().insert(script)
    return profile


#: Where the answer goes; set by :func:`main` (see ``bridge.private_stdout``).
_out: Any = None


def _reply(result: dict[str, Any]) -> None:
    out = _out or sys.stdout
    out.write(json.dumps(result) + "\n")
    out.flush()


def run(request: dict[str, Any]) -> dict[str, Any]:
    url, state = bridge.check_request(request)

    app = QApplication.instance() or QApplication([sys.argv[0], "--name", "nadare-signin"])
    app.setApplicationName("nadare-signin")
    app.setDesktopFileName("io.github.frostlinuxdev.Nadare")
    result: dict[str, Any] = {"ok": False, "reason": "closed"}

    profile = _profile(app)
    page = _Page(profile, state)
    channel = QWebChannel(page)
    host = _Channel()
    channel.registerObject("nadare", host)
    page.setWebChannel(channel)
    view = QWebEngineView()
    view.setPage(page)
    window = QWidget()
    window.setWindowTitle(TITLE)
    window.resize(560, 720)
    hint = QLabel(bridge.BROWSER_HINT)
    hint.setWordWrap(True)
    hint.setMargin(8)
    hint.hide()  # only once the browser is in play
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(hint)
    layout.addWidget(view, 1)

    def show_hint() -> None:
        hint.show()

    def finish(token: str) -> None:
        if result.get("ok"):
            return
        result.clear()
        result.update(ok=True, token=token)
        # Answer now: the web engine can crash while it shuts down, and a lost answer would be
        # a lost sign-in.
        _reply(result)
        QTimer.singleShot(0, window.close)

    page.landed.connect(finish)

    relay = _Relay()  # the loopback answers on its own thread; the signal brings it to this one
    returned = loopback.Loopback(state, relay.got.emit)

    def deliver(message: str) -> None:
        # The browser finished the social sign-in; the page completes it and lands. Only
        # Netmarble's page gets it, not wherever the window may have wandered since.
        if not bridge.may_deliver(page.url().toString()):
            return
        page.runJavaScript(f"window.__nadareDeliver('sendToWebview', {json.dumps(message)})")
        window.raise_()
        window.activateWindow()

    relay.got.connect(deliver)

    def on_page(raw: str) -> None:
        action = bridge.decide(
            raw, return_url=returned.redirect_url, page_url=page.url().toString()
        )
        if action.kind == "open_browser":
            show_hint()  # first: still there if the browser fails to open
            QDesktopServices.openUrl(QUrl(action.url))
        elif action.kind == "token":
            finish(action.token)

    host.message.connect(on_page)

    def give_up() -> None:
        if not result.get("ok"):
            result.update(reason="timeout")
            window.close()

    QTimer.singleShot(TIMEOUT_MS, give_up)
    app.setQuitOnLastWindowClosed(True)
    window.show()
    view.load(QUrl(url))
    try:
        app.exec()
    finally:
        returned.close()
    return result


def main() -> int:
    global _out
    _out = bridge.private_stdout()  # first: nothing else may print where the answer goes
    line = sys.stdin.readline()
    try:
        request = json.loads(line)
        if not isinstance(request, dict):
            raise ValueError("not an object")
    except ValueError:
        _reply({"ok": False, "reason": "bad request"})
        return 2
    try:
        result = run(request)
    except netmarble.NetmarbleError as exc:
        result = {"ok": False, "reason": str(exc)}
    if not result.get("ok"):
        _reply(result)  # a token was answered the moment it arrived
    return 0 if result.get("ok") else 1


def entry() -> None:
    """Run, then leave without the interpreter's teardown (also the packaged program's start)."""
    code = main()
    if _out is not None:
        _out.flush()
    sys.stderr.flush()
    # Destroying the web engine's objects out of order traps in Chromium (seen on the KDE rig,
    # 2026-11-29), and there is nothing left to save.
    os._exit(code)


if __name__ == "__main__":
    entry()
