# SPDX-License-Identifier: GPL-3.0-or-later
"""A sharp, right-coloured taskbar icon for Silver Palace's X11 window (#2578).

Wine makes the window icon from the exe's icon. Silver Palace's is one PNG without an alpha
channel, and Wine's PNG loader swaps red and blue for that kind (``load_png`` converts to
BGR only for PNGs with alpha), then hands the window a 32 px copy. The taskbar showed it
blurry and in the wrong colours.

So while the game runs, Nadare writes the game's own art (the shortcut icon if one was made,
else the icon or cover art) into ``_NET_WM_ICON`` of the game's windows, at :data:`SIZES`,
once per window. Only windows whose owner is in the game's process tree are touched, by
the same rule Stop uses. Only the games in :data:`GAMES` get this; another game with the
same exe icon is one more entry there.

The window class is not changed: Proton derives it from the Steam app id, and an id also
picks Proton's per-game fixes, so a made-up id could apply another game's fix.

On native Wayland the game's window is not an X11 window: nothing is found, nothing is
written, and the compositor shows whatever icon it finds for the window, as before.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from . import gameicons, imagecodec, launch_window, x11icon, x11windows

log = logging.getLogger(__name__)

#: Backend kinds whose window icon Wine spoils: Silver Palace (#2578).
GAMES = frozenset({"direct-silverpalace"})
#: The image sizes written, largest first. Taskbars use 16 to 64 px, more on HiDPI screens.
SIZES = (256, 128, 64, 32)
#: How often the game's windows are looked for; a restart of the game opens a new one.
INTERVAL = 2.0


def icon_data(images: Iterable[tuple[int, list[int]]]) -> list[int]:
    """``_NET_WM_ICON`` values for square ``(side, pixels)`` images, largest first.

    An image whose pixel count does not match its side is left out.
    """
    out: list[int] = []
    for side, pixels in sorted(images, key=lambda item: item[0], reverse=True):
        if side > 0 and len(pixels) == side * side:
            out += [side, side, *pixels]
    return out


def build_icon(source: Path | None) -> list[int] | None:
    """The icon values made from the image at ``source``, or ``None`` (no art or no codec)."""
    if source is None:
        return None
    images = []
    for side in SIZES:
        pixels = imagecodec.argb_square(source, side)
        if pixels:
            images.append((side, pixels))
    return icon_data(images) or None


def icon_source(profile: str, data: Mapping[str, Any]) -> Path | None:
    """The image the window icon is made from: the shortcut icon, else the game's art."""
    return gameicons.existing(profile) or gameicons.source_image(data)


class IconKeeper:
    """One check per :meth:`step`: give each new game window the icon."""

    def __init__(
        self,
        game_pids: Callable[[], list[int]],
        source: Callable[[], Path | None],
        *,
        proc_root: Path = Path("/proc"),
    ):
        self._game_pids = game_pids
        self._source = source
        self._evidence = launch_window.WindowEvidence(set(), proc_root=proc_root)
        self._build = build_icon
        self._data: list[int] | None = None
        self._made = False
        self._done: set[int] = set()

    def _icon(self) -> list[int] | None:
        """The icon values, made once per launch (``None`` for good when there is no art)."""
        if not self._made:
            self._made = True
            self._data = self._build(self._source())
        return self._data

    def _game_windows(self, pids: list[int]) -> list[int]:
        """The game's shown windows, owned by the same rule Stop uses."""
        windows = x11windows.list_windows_owned()
        if not windows:
            return []
        found = dict(windows)
        try:
            clients = x11windows.client_pids(found)
        except Exception:  # noqa: BLE001 - the X server's view is optional
            clients = None
        # The X server's own owner first: a host pid, so a Sandboxed game's window counts
        # even though it carries a namespace pid. The rest only by a host-tree _NET_WM_PID.
        owned = self._evidence.owned_by_client(pids, clients) if clients else {}
        rest = {w: p for w, p in found.items() if not clients or w not in clients}
        owned.update(self._evidence.owned_windows(pids, rest))
        return sorted(owned)

    def step(self) -> list[int]:
        """Write the icon to each game window not written yet; the windows written."""
        if self._made and self._data is None:
            return []
        pids = self._game_pids()
        if not pids:
            return []
        wanted = [w for w in self._game_windows(pids) if w not in self._done]
        if not wanted:
            return []
        data = self._icon()
        if data is None:
            return []
        done = x11icon.set_icon(wanted, data) or []
        self._done.update(done)
        if done:
            log.debug("game window icon set on %s", done)
        return done


@contextlib.contextmanager
def keep(backend, game_pids, source: Callable[[], Path | None], cancel):
    """Give the game's windows the icon while the ``with`` block (the launch) runs.

    Only for a backend whose kind is in :data:`GAMES`. ``game_pids`` is its process rule (see
    ``GameBackend.game_pids``); without one, or without an X display, nothing runs. Never
    raises into Play.
    """
    if (
        getattr(backend, "kind", None) not in GAMES
        or game_pids is None
        or not os.environ.get("DISPLAY")
    ):
        yield
        return
    done = threading.Event()

    def run() -> None:
        warned = False
        keeper: IconKeeper | None = None
        while not cancel.cancelled:
            if done.wait(INTERVAL):
                return
            try:
                # Made here, not on Play's thread: nothing in it may break the launch.
                keeper = keeper or IconKeeper(game_pids, source)
                keeper.step()
            except Exception:  # noqa: BLE001 - an icon is a nicety, never a launch failure
                if not warned:
                    warned = True
                    log.warning("game window icon failed; still trying", exc_info=True)

    thread = threading.Thread(target=run, name="game-window-icon", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=0.5)


def _game_pids(backend):
    """``backend.game_pids()``, or ``None``: the icon keeper must never block a launch."""
    rule = getattr(backend, "game_pids", None)
    if not callable(rule):
        return None
    try:
        return rule()
    except Exception:  # noqa: BLE001 - an optional observation, not a launch failure
        log.debug("no process rule for the window icon", exc_info=True)
        return None


def for_launch(backend, profile: str, config, cancel):
    """:func:`keep` for ``nadare launch``: shortcuts, Steam and Gaming Mode start games there."""

    def source() -> Path | None:
        data = getattr(config, "data", None) or {}
        return icon_source(profile, (data.get("profiles") or {}).get(profile) or {})

    return keep(backend, _game_pids(backend), source, cancel)
