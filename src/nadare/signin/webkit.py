# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The sign-in window on the desktop's own web engine (WebKitGTK 4.1, GTK 3).

Same protocol and same page handling as :mod:`.__main__`, but it needs no download: it runs
on the system's Python with PyGObject, which most desktops ship (Ubuntu, Mint, Zorin, Fedora
Atomic). Nadare starts it with ``python3 -I`` (see ``core.signin_helper.system_window``).

It must import nothing outside the standard library, ``gi`` and the few Nadare modules listed
in ``core.signin_helper.SYSTEM_WINDOW_SOURCES``: those are all the system Python can see.
The web engine is imported only once the request checks out.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from ..core import netmarble
from . import bridge, loopback

#: Give up after this long, like the paste-back sign-in does.
TIMEOUT_MS = 15 * 60 * 1000
TITLE = "Nadare: sign in"


#: Where the answer goes; set by :func:`main` (see ``bridge.private_stdout``).
_out: Any = None


def _reply(result: dict[str, Any]) -> None:
    out = _out or sys.stdout
    out.write(json.dumps(result) + "\n")
    out.flush()


def _engine() -> tuple[Any, Any, Any, Any]:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gio, GLib, Gtk, WebKit2

    return Gio, GLib, Gtk, WebKit2


def _message_text(message: Any) -> str:
    # WebKit2 4.1 hands over a JavascriptResult; newer builds can hand over the value itself.
    value = message.get_js_value() if hasattr(message, "get_js_value") else message
    return value.to_string() if value.is_string() else ""


def run(request: dict[str, Any]) -> dict[str, Any]:
    url, state = bridge.check_request(request)
    Gio, GLib, Gtk, WebKit2 = _engine()  # noqa: N806

    GLib.set_prgname("nadare-signin")
    GLib.set_application_name(TITLE)
    if not Gtk.init_check(None)[0]:
        return {"ok": False, "reason": "no display"}
    result: dict[str, Any] = {"ok": False, "reason": "closed"}

    content = WebKit2.UserContentManager()
    content.add_script(
        WebKit2.UserScript.new(
            bridge.shim(bridge.WEBKIT_CONNECT),
            WebKit2.UserContentInjectedFrames.TOP_FRAME,
            WebKit2.UserScriptInjectionTime.START,
            None,
            None,
        )
    )
    content.register_script_message_handler("nadare")
    # Off the record: no cookies, cache or storage on disk.
    view = WebKit2.WebView(is_ephemeral=True, user_content_manager=content)
    settings = view.get_settings()
    settings.set_enable_write_console_messages_to_stdout(False)  # stdout carries the answer
    settings.set_enable_developer_extras(False)

    window = Gtk.Window(title=TITLE)
    window.set_default_size(560, 720)
    window.set_icon_name("io.github.frostlinuxdev.Nadare")
    hint = Gtk.Label(label=bridge.BROWSER_HINT, wrap=True, xalign=0.0, margin=8)
    hint.set_no_show_all(True)  # only once the browser is in play
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.pack_start(hint, False, False, 0)
    box.pack_start(view, True, True, 0)
    window.add(box)

    def show_hint() -> None:
        hint.show()

    window.connect("destroy", lambda *_: Gtk.main_quit())

    def finish(token: str) -> None:
        if result.get("ok"):
            return
        result.clear()
        result.update(ok=True, token=token)
        _reply(result)  # answer now, before anything in the teardown can go wrong
        GLib.idle_add(window.destroy)

    def on_policy(_view: Any, decision: Any, kind: Any) -> bool:
        navigation = (
            WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
            WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
        )
        if kind not in navigation:
            return False
        target = decision.get_navigation_action().get_request().get_uri() or ""
        if not bridge.allowed_scheme(target):
            decision.ignore()  # nm*:// deep links and anything else odd
            return True
        token = bridge.landing_token(target, state)
        if token is not None:
            decision.ignore()
            finish(token)
            return True
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()  # no pop-ups, like the Qt window
            return True
        return False

    view.connect("decide-policy", on_policy)

    def deliver(message: str) -> bool:
        # The browser finished the social sign-in; the page completes it and lands. Only
        # Netmarble's page gets it, not wherever the window may have wandered since.
        if not bridge.may_deliver(view.get_uri() or ""):
            return False
        script = f"window.__nadareDeliver('sendToWebview', {json.dumps(message)})"
        if hasattr(view, "evaluate_javascript"):
            view.evaluate_javascript(script, -1, None, None, None, None, None)
        else:
            view.run_javascript(script, None, None, None)
        window.present()
        return False  # once

    returned = loopback.Loopback(state, lambda message: GLib.idle_add(deliver, message))

    def on_page(_content: Any, message: Any) -> None:
        action = bridge.decide(
            _message_text(message),
            return_url=returned.redirect_url,
            page_url=view.get_uri() or "",
        )
        if action.kind == "open_browser":
            show_hint()  # first: still there if the browser fails to open
            Gio.AppInfo.launch_default_for_uri(action.url, None)
        elif action.kind == "token":
            finish(action.token)

    content.connect("script-message-received::nadare", on_page)

    def give_up() -> bool:
        if not result.get("ok"):
            result.update(reason="timeout")
            window.destroy()
        return False

    GLib.timeout_add(TIMEOUT_MS, give_up)
    window.show_all()
    view.load_uri(url)
    try:
        Gtk.main()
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
    except Exception as exc:  # noqa: BLE001 - gi, the typelib or its library is missing or broken
        result = {"ok": False, "reason": f"no web engine ({type(exc).__name__}: {exc})"}
    if not result.get("ok"):
        _reply(result)  # a token was answered the moment it arrived
    return 0 if result.get("ok") else 1


def entry() -> None:
    code = main()
    if _out is not None:
        _out.flush()
    sys.stderr.flush()
    os._exit(code)  # skip the interpreter's teardown, like the Qt window


if __name__ == "__main__":
    entry()
