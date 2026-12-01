# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""``nadare login`` for a sign-in that ends with pasting an address (Mongil).

The GUI shows a paste box; on the command line the link is printed and the address is
read from standard input.
"""

from __future__ import annotations

import sys
import threading
from typing import Any

from .core.backends import GameBackend
from .core.events import Event


def print_ask(event: Event) -> None:
    """Show the sign-in link and how to hand back the address."""
    data = event.data or {}
    if not data.get("netmarble_paste"):
        return
    url = str(data.get("login_url") or "")
    if url and url not in (event.message or ""):
        print(f"  {url}", flush=True)
    print("  Paste the address here and press Enter:", flush=True)


def takes_paste(backend: Any) -> bool:
    """Whether this game's sign-in waits for a pasted address."""
    cls = backend if isinstance(backend, type) else type(backend)
    hook = getattr(cls, "submit_login_paste", None)
    return hook is not None and hook is not GameBackend.submit_login_paste


def feed(backend: Any, name: str, lines: Any, out: Any) -> None:
    """Hand each pasted line to the waiting sign-in until one is taken."""
    for raw in lines:
        text = raw.strip()
        if not text:
            continue
        problem = backend.submit_login_paste(name, text)
        if problem is None:
            return
        print(f"  {problem}", file=out, flush=True)


def start_reader(backend: Any, name: str) -> None:
    """Read the pasted address from stdin while ``backend.login()`` waits for it."""
    if not takes_paste(backend):
        return
    threading.Thread(
        target=feed,
        args=(backend, name, sys.stdin, sys.stderr),
        daemon=True,
        name="nadare-login-paste",
    ).start()
