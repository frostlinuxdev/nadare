# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Say what a slow ``nadare launch`` from a shortcut is doing (#2825).

A menu or desktop shortcut has no window and no terminal. When a start first has to set
something up (WebView2, a runner) nothing showed for minutes. After a few seconds without the
game a notification now names the current step; it goes away when the game starts or fails.
Steam's Game Mode shows no notifications and has its own launch screen, so it gets none.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from . import launchnotice
from .core import i18n
from .core.events import Event

log = logging.getLogger(__name__)

#: A start quicker than this shows nothing.
DELAY = 4.0
#: How often a changed step is looked for.
EVERY = 1.0

#: The last step line of each kind of backend, right before the game or its launcher runs.
_STARTS = re.compile(r"(?:^|: )(?:launching|starting the game\b)|^Starting ", re.IGNORECASE)


def starts_game(event: Event) -> bool:
    return event.kind == "step" and bool(_STARTS.search(event.message or ""))


def _show(summary: str, body: str, replaces: int = 0) -> int:
    from .gui import notify

    return notify.show(summary, body, replaces)


def _close(number: int) -> None:
    from .gui import notify

    notify.close(number)


class _Progress:
    def __init__(self, title: str, delay: float, every: float) -> None:
        self._summary = i18n.translate("Starting {title}", title=title)
        self._step = i18n.translate("Getting the game ready…")
        self._delay = delay
        self._every = every
        self._over = threading.Event()
        self._lock = threading.Lock()  # one call to the service at a time
        self._number = 0
        threading.Thread(target=self._run, name="nadare-start-notice", daemon=True).start()

    def note(self, event: Event) -> None:
        if starts_game(event):
            self.end()
        elif event.kind == "step" and event.message:
            self._step = event.message

    def _run(self) -> None:
        shown = ""
        wait = self._delay
        while not self._over.wait(wait):
            wait = self._every
            step = self._step
            if step == shown:
                continue
            with self._lock:
                if self._over.is_set():
                    return
                try:
                    self._number = _show(self._summary, step, self._number)
                except Exception:  # noqa: BLE001 - a notification never stops a launch
                    log.debug("could not show the start notification", exc_info=True)
                    return
            if not self._number:
                return  # nothing shows notifications here
            shown = step

    def end(self) -> None:
        self._over.set()
        with self._lock:
            number, self._number = self._number, 0
            if not number:
                return
            try:
                _close(number)
            except Exception:  # noqa: BLE001 - as above
                log.debug("could not close the start notification", exc_info=True)


@contextmanager
def during(ctx: Any, title: str, *, delay: float = DELAY, every: float = EVERY) -> Iterator[None]:
    """Watch ``ctx``'s events while it starts a game from a shortcut."""
    emit = getattr(ctx, "emit", None)
    if emit is None or launchnotice.has_terminal() or launchnotice.in_game_mode():
        yield
        return
    progress = _Progress(title, delay, every)

    def watched(event: Event) -> None:
        progress.note(event)
        emit(event)

    ctx.emit = watched
    try:
        yield
    finally:
        ctx.emit = emit
        progress.end()


__all__ = ["during", "starts_game"]


def for_game(backend, name: str, config):
    """:func:`during` for ``name``'s start, under the title the player knows it by."""
    profile = (getattr(config, "profiles", None) or {}).get(name) or {}
    return during(getattr(backend, "ctx", None), str(profile.get("title") or name))
