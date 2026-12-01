# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""What to do with a message from the sign-in page, and with a page it navigates to.

Kept free of the web engine so it can be tested on its own. The page talks to its host the
way it talks to Netmarble's launcher; only the few requests below are acted on.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from typing import TextIO
from urllib.parse import parse_qs, quote, urlsplit

from ..core import netmarble

#: The page asks the host to open a social sign-in (Google, Apple) in the system browser.
OPEN_BROWSER = ("openSnsLoginToLauncher", "openPopToLauncher")
#: The page hands the host the finished sign-in.
CALLBACK = "callbackLauncher"
#: Shown above the page once the social sign-in moves to the browser. The browser hands the
#: result back over 127.0.0.1, and Firefox and Chrome ask the player before a site may do that.
BROWSER_HINT = (
    "Finish the sign-in in your browser. If it asks to let Netmarble reach apps or services "
    "on this device, choose Allow: that is how the sign-in gets back to Nadare."
)
TOKEN_KEYS = ("accessToken", "launcherToken", "token")


@dataclass(frozen=True)
class Action:
    kind: str  # "open_browser", "token" or "ignore"
    url: str = ""
    token: str = ""


IGNORE = Action("ignore")

#: The page talks to Netmarble's launcher through ``window.ipcRenderer``; this stands in for it
#: and forwards every call to the host as a JSON list ``[kind, channel, args]``. ``CONNECT`` is
#: the engine's own way to reach the host; it calls ``ready(host)``, where ``host.send(text)``
#: hands one message over.
_SHIM = r"""
(function () {
  if (window.ipcRenderer) return;
  var queue = [], host = null, listeners = {};
  function post(kind, channel, args) {
    var s = JSON.stringify([kind, channel, args]);
    if (host) host.send(s); else queue.push(s);
  }
  function ready(h) {
    host = h;
    queue.forEach(function (s) { host.send(s); });
    queue = [];
  }
  window.ipcRenderer = {
    sendToHost: function (c) { post("sendToHost", c, [].slice.call(arguments, 1)); },
    send: function (c) { post("send", c, [].slice.call(arguments, 1)); },
    invoke: function (c) {
      post("invoke", c, [].slice.call(arguments, 1)); return Promise.resolve(null);
    },
    receive: function (c, cb) { (listeners[c] = listeners[c] || []).push(cb); },
    on: function (c, cb) {
      (listeners[c] = listeners[c] || []).push(function (a) { cb({}, a); });
    }
  };
  window.__nadareDeliver = function (c, arg) {
    (listeners[c] || []).forEach(function (f) { f(arg); });
    return (listeners[c] || []).length;
  };
  CONNECT
})();
"""
#: Qt WebEngine: through QWebChannel (its qwebchannel.js is loaded first).
QT_CONNECT = "new QWebChannel(qt.webChannelTransport, function (ch) { ready(ch.objects.nadare); });"
#: WebKitGTK: through the script message handler named ``nadare``.
WEBKIT_CONNECT = (
    "ready({send: function (s) { window.webkit.messageHandlers.nadare.postMessage(s); }});"
)


def shim(connect: str) -> str:
    return _SHIM.replace("CONNECT", connect, 1)


_netmarble_https = netmarble.is_netmarble_https


def private_stdout() -> TextIO:
    """Keep stdout for the one answer line.

    The web engine, graphics drivers and GTK may print to file descriptor 1, and Nadare
    reads the answer from there. This moves the real stdout to a private descriptor, points
    1 (and ``sys.stdout``) at ``/dev/null``, and returns the private one for the answer."""
    sys.stdout.flush()
    answer = os.fdopen(os.dup(1), "w", encoding="utf-8")
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    os.close(null)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - lives as long as we do
    return answer


def may_deliver(page_url: str) -> bool:
    """Whether the browser's result may be handed to the page now showing: only Netmarble's."""
    return _netmarble_https(page_url)


def check_request(request: dict) -> tuple[str, str]:
    """The sign-in address and state the window was asked to open, once they check out."""
    url = str(request.get("url", ""))
    state = netmarble.check_state(str(request.get("state", "")))
    if not url.startswith("https://members.netmarble.com/"):
        raise netmarble.NetmarbleError("not a Netmarble sign-in address")
    return url, state


def allowed_scheme(url: str) -> bool:
    """Pages the window may navigate to: no ``nm*://`` deep links or anything else odd."""
    try:
        return urlsplit(url).scheme in ("https", "about", "blob")
    except ValueError:
        return False


def decide(raw: str, *, return_url: str, page_url: str) -> Action:
    """What to do with ``raw``, a message from the page at ``page_url``. Only Netmarble's own
    page may open the browser or hand over a token."""
    if not _netmarble_https(page_url):
        return IGNORE
    try:
        kind, channel, args = json.loads(raw)
    except (ValueError, TypeError):
        return IGNORE
    if kind != "sendToHost" or not isinstance(args, list) or not args:
        return IGNORE
    first = args[0]
    if not isinstance(first, str):
        return IGNORE
    if channel in OPEN_BROWSER:
        if not _netmarble_https(first):
            return IGNORE
        sep = "&" if "?" in first else "?"
        return Action("open_browser", url=f"{first}{sep}redirectUrl={quote(return_url, safe='')}")
    if channel == CALLBACK:
        query = parse_qs(first.lstrip("?"))
        for key in TOKEN_KEYS:
            values = query.get(key, [])
            if len(values) == 1 and netmarble.looks_like_token(values[0]):
                return Action("token", token=values[0])
    return IGNORE


def landing_token(url: str, state: str) -> str | None:
    """The token if ``url`` is this sign-in's landing page, else ``None``."""
    if not _netmarble_https(url):
        return None
    if (urlsplit(url).hostname or "").lower() == "members.netmarble.com":
        return None
    try:
        return netmarble.token_from_paste(url, state)
    except netmarble.NetmarbleError:
        return None
