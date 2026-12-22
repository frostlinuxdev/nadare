# SPDX-License-Identifier: GPL-3.0-or-later
"""Silver Palace's X11 window gets a sharp, right-coloured taskbar icon from its art (#2578).

Wine gives the window a 32 px icon made from the exe's RGB PNG with red and blue swapped.
Nadare writes the game's own art into ``_NET_WM_ICON`` of the game's windows (and only
those), once per window, for the games in ``windowicon.GAMES`` only. No real display:
libX11 and the window list are fakes.
"""

from __future__ import annotations

import ctypes
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from nadare.core import imagecodec, windowicon, x11icon, x11windows
from nadare.core.config import Config
from nadare.core.events import Cancel
from nadare.gui import workers

ICON = [2, 2, 1, 2, 3, 4]  # a 2x2 icon: width, height, four ARGB pixels


# ---- the icon data ------------------------------------------------------------
def test_icon_data_puts_each_size_after_its_width_and_height_largest_first():
    assert windowicon.icon_data([(1, [7]), (2, [1, 2, 3, 4])]) == [2, 2, 1, 2, 3, 4, 1, 1, 7]


def test_icon_data_drops_an_image_of_the_wrong_length():
    assert windowicon.icon_data([(2, [1, 2, 3]), (1, [9])]) == [1, 1, 9]


def test_build_icon_asks_the_codec_for_every_size(monkeypatch, tmp_path):
    asked = []

    def argb(source, size):
        asked.append(size)
        return [size] * (size * size)

    monkeypatch.setattr(imagecodec, "argb_square", argb)
    data = windowicon.build_icon(tmp_path / "art.png")
    assert asked == list(windowicon.SIZES)
    assert data[:3] == [256, 256, 256]
    assert len(data) == sum(2 + s * s for s in windowicon.SIZES)


def test_build_icon_without_art_or_codec_is_none(monkeypatch, tmp_path):
    assert windowicon.build_icon(None) is None
    monkeypatch.setattr(imagecodec, "argb_square", lambda source, size: None)
    assert windowicon.build_icon(tmp_path / "art.png") is None


# ---- the keeper -----------------------------------------------------------------
class FakeX:
    """The window list, the X server's client pids and the icons on each window."""

    def __init__(self, windows, clients=None):
        self.windows = windows
        self.clients = clients
        self.written = []

    def install(self, monkeypatch):
        monkeypatch.setattr(x11windows, "list_windows_owned", lambda: list(self.windows))
        monkeypatch.setattr(x11windows, "client_pids", lambda ids: self.clients)

        def set_icon(ids, data):
            ids = list(ids)
            self.written.append((ids, data))
            return ids

        monkeypatch.setattr(x11icon, "set_icon", set_icon)
        return self


def keeper(tmp_path, pids=(7,), data=ICON):
    built = []

    def source():
        built.append("art")
        return tmp_path / "art.png"

    k = windowicon.IconKeeper(lambda: list(pids), source, proc_root=tmp_path / "no-proc")
    k._build = lambda path: data  # the codec is tested on its own
    return k, built


def test_the_game_window_gets_the_art_and_another_program_s_window_does_not(monkeypatch, tmp_path):
    x = FakeX([(11, 7), (12, 99)]).install(monkeypatch)
    k, _ = keeper(tmp_path)
    assert k.step() == [11]
    assert x.written == [([11], ICON)]


def test_a_sandboxed_game_s_window_is_found_by_its_x_client(monkeypatch, tmp_path):
    # The window carries the namespace pid 3; the X server names the host pid 7.
    x = FakeX([(11, 3), (12, 3)], clients={11: 7, 12: 555}).install(monkeypatch)
    k, _ = keeper(tmp_path)
    assert k.step() == [11]
    assert x.written[0][0] == [11]


def test_each_window_gets_the_icon_once_and_a_new_window_gets_it_too(monkeypatch, tmp_path):
    # Silver Palace never resets its icon; a restart opens a new window.
    x = FakeX([(11, 7)]).install(monkeypatch)
    k, built = keeper(tmp_path)
    assert k.step() == [11]
    assert k.step() == []
    x.windows.append((13, 7))
    assert k.step() == [13]
    assert x.written == [([11], ICON), ([13], ICON)]
    assert built == ["art"]  # the art is made once per launch


def test_no_art_means_no_icon_and_no_retry(monkeypatch, tmp_path):
    x = FakeX([(11, 7)]).install(monkeypatch)
    k, built = keeper(tmp_path, data=None)
    assert k.step() == []
    assert k.step() == []
    assert x.written == [] and built == ["art"]


def test_no_game_process_or_no_x11_does_nothing(monkeypatch, tmp_path):
    x = FakeX([(11, 7)]).install(monkeypatch)
    k, _ = keeper(tmp_path, pids=())
    assert k.step() == []
    monkeypatch.setattr(x11windows, "list_windows_owned", lambda: None)  # native Wayland
    k, _ = keeper(tmp_path)
    assert k.step() == []
    assert x.written == []


SP = SimpleNamespace(kind="direct-silverpalace")


def test_only_silver_palace_gets_the_icon():
    from nadare.backends.direct_silverpalace import SilverPalaceBackend

    assert SilverPalaceBackend.kind in windowicon.GAMES
    assert windowicon.GAMES == frozenset({SilverPalaceBackend.kind})


def test_keep_for_another_game_starts_nothing(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":1")
    before = threading.active_count()
    for backend in (SimpleNamespace(kind="direct-wuwa"), object()):
        with windowicon.keep(backend, lambda: [7], lambda: None, Cancel()):
            assert threading.active_count() == before


def test_keep_without_a_process_rule_starts_nothing(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":1")
    before = threading.active_count()
    with windowicon.keep(SP, None, lambda: None, Cancel()):
        assert threading.active_count() == before


def test_keep_without_an_x_display_starts_nothing(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    before = threading.active_count()
    with windowicon.keep(SP, lambda: [7], lambda: None, Cancel()):
        assert threading.active_count() == before


def test_keep_polls_while_the_game_runs_and_stops_after(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr(windowicon, "INTERVAL", 0.01)
    steps = []
    monkeypatch.setattr(windowicon.IconKeeper, "step", lambda self: steps.append(1) or [])
    with windowicon.keep(SP, lambda: [7], lambda: None, Cancel()):
        deadline = time.monotonic() + 2
        while len(steps) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(steps) >= 3
    count = len(steps)
    time.sleep(0.05)
    assert len(steps) == count  # the thread ended with the launch


def test_a_failing_step_never_breaks_play(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr(windowicon, "INTERVAL", 0.01)
    steps = []

    def boom(self):
        steps.append(1)
        raise RuntimeError("x went away")

    monkeypatch.setattr(windowicon.IconKeeper, "step", boom)
    with windowicon.keep(SP, lambda: [7], lambda: None, Cancel()):
        deadline = time.monotonic() + 2
        while len(steps) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(steps) >= 2  # it kept trying


def test_icon_source_prefers_the_made_shortcut_icon(monkeypatch, tmp_path):
    made = tmp_path / "nadare-sp.png"
    art = tmp_path / "cover.png"
    monkeypatch.setattr(windowicon.gameicons, "existing", lambda profile: made)
    monkeypatch.setattr(windowicon.gameicons, "source_image", lambda data: art)
    assert windowicon.icon_source("sp", {}) == made
    monkeypatch.setattr(windowicon.gameicons, "existing", lambda profile: None)
    assert windowicon.icon_source("sp", {}) == art


# ---- libX11: writing _NET_WM_ICON ------------------------------------
class FakeLib:
    """Just enough of libX11 for :mod:`x11icon`: the writes are recorded."""

    def __init__(self, props):
        self.props = props
        self.changes = []
        self.closed = 0

    def XOpenDisplay(self, name):
        return 1

    def XCloseDisplay(self, display):
        self.closed += 1

    def XSetErrorHandler(self, handler):
        return None

    def XInternAtom(self, display, name, only):
        assert name == b"_NET_WM_ICON"
        return 300

    def XFlush(self, display):
        return 1

    def XChangeProperty(self, display, window, atom, kind, fmt, mode, data, count):
        values = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
        self.changes.append((window, atom, kind, fmt, mode, [values[i] for i in range(count)]))
        return 1


def test_set_icon_writes_32_bit_cardinals_replacing_the_old_ones(monkeypatch):
    lib = FakeLib({})
    monkeypatch.setattr(x11icon, "_load", lambda: lib)
    pixel = 0xFFFF0000  # opaque red, above the signed 32-bit range
    assert x11icon.set_icon([11], [1, 1, pixel]) == [11]
    assert lib.changes == [(11, 300, 6, 32, 0, [1, 1, pixel])]


def test_without_libx11_or_a_display_nothing_is_known(monkeypatch):
    monkeypatch.setattr(x11icon, "_load", lambda: None)
    assert x11icon.set_icon([11], ICON) is None
    lib = FakeLib({})
    lib.XOpenDisplay = lambda name: None
    monkeypatch.setattr(x11icon, "_load", lambda: lib)
    assert x11icon.set_icon([11], ICON) is None
    assert lib.changes == []


def test_the_icon_calls_share_the_window_walk_lock(monkeypatch):
    seen = []
    lib = FakeLib({})
    lib.XOpenDisplay = lambda name: seen.append(x11windows._WALK_LOCK.locked()) or 1
    monkeypatch.setattr(x11icon, "_load", lambda: lib)
    x11icon.set_icon([11], ICON)
    assert seen == [True]


# ---- the Qt codec ---------------------------------------------------------------
def test_the_qt_codec_gives_argb_pixels_of_the_centre_square(tmp_path):
    pytest.importorskip("PyQt6")
    from PyQt6.QtGui import QColor, QImage

    from nadare.qtbridge.images import QtImageCodec

    image = QImage(30, 10, QImage.Format.Format_ARGB32)
    image.fill(QColor(0, 0, 255))
    for x in range(10, 20):
        for y in range(10):
            image.setPixelColor(x, y, QColor(255, 0, 0))
    path = tmp_path / "wide.png"
    assert image.save(str(path))
    pixels = QtImageCodec().argb_square(path, 4)
    assert pixels == [0xFFFF0000] * 16


def test_the_qt_codec_cannot_read_a_broken_file(tmp_path):
    pytest.importorskip("PyQt6")
    from nadare.qtbridge.images import QtImageCodec

    path = tmp_path / "broken.png"
    path.write_bytes(b"not an image")
    assert QtImageCodec().argb_square(path, 4) is None


def test_imagecodec_argb_square_without_a_codec_is_none(monkeypatch, tmp_path):
    monkeypatch.setattr(imagecodec, "_codec", None)
    assert imagecodec.argb_square(tmp_path / "a.png", 4) is None


# ---- wiring: Play keeps the icon for the whole launch ----------------------------
def test_play_keeps_the_game_window_icon_while_the_game_runs(monkeypatch, tmp_path):
    cfg = Config()
    cfg.data.setdefault("profiles", {})["g"] = {"name": "Silver Palace"}
    worker = workers.BackendWorker(cfg, "g", "launch")
    pids = lambda: [10]  # noqa: E731
    backend = SimpleNamespace(game_pids=lambda: pids)
    order = []
    art = tmp_path / "art.png"
    monkeypatch.setattr(
        windowicon,
        "icon_source",
        lambda profile, data: (
            art if (profile, data.get("name")) == ("g", "Silver Palace") else None
        ),
    )

    @contextmanager
    def keep(game, actual, source, cancel):
        assert game is backend and actual is pids and cancel is worker._cancel_token
        assert source() == art
        order.append("keep")
        yield
        order.append("end")

    monkeypatch.setattr(windowicon, "keep", keep)
    monkeypatch.setattr(workers.launchgate, "play", lambda b: order.append("play") or 0)
    assert worker._dispatch(backend) == 0
    assert order == ["keep", "play", "end"]


def test_a_keeper_that_cannot_be_made_never_breaks_play(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr(windowicon, "INTERVAL", 0.01)
    made = []

    def broken(*args, **kwargs):
        made.append(1)
        raise TypeError("no keeper")

    monkeypatch.setattr(windowicon, "IconKeeper", broken)
    with windowicon.keep(SP, lambda: [7], lambda: None, Cancel()):
        deadline = time.monotonic() + 2
        while not made and time.monotonic() < deadline:
            time.sleep(0.01)
    assert made


def test_cli_launch_keeps_the_game_window_icon_too(monkeypatch, tmp_path):
    """`nadare launch` (desktop and Steam shortcuts, Gaming Mode) gets the icon as Play does."""
    from nadare import app

    cfg = Config()
    cfg.data.setdefault("profiles", {})["sp"] = {"name": "Silver Palace"}
    cancel = Cancel()
    pids = lambda: [10]  # noqa: E731
    backend = SimpleNamespace(game_pids=lambda: pids)
    art = tmp_path / "art.png"
    order = []
    monkeypatch.setattr(
        windowicon,
        "icon_source",
        lambda profile, data: (
            art if (profile, data.get("name")) == ("sp", "Silver Palace") else None
        ),
    )

    @contextmanager
    def keep(game, actual, source, token):
        assert game is backend and actual is pids and token is cancel
        assert source() == art
        order.append("keep")
        yield
        order.append("end")

    monkeypatch.setattr(windowicon, "keep", keep)
    monkeypatch.setattr("nadare.core.launchgate.play", lambda b, **k: order.append("play") or 0)
    assert app._launch_backend(backend, "sp", config=cfg, cancel=cancel) == 0
    assert order == ["keep", "play", "end"]


def test_cli_launch_without_a_process_rule_starts_no_keeper(monkeypatch):
    from nadare import app

    seen = []

    @contextmanager
    def keep(game, actual, source, token):
        seen.append(actual)
        yield

    monkeypatch.setattr(windowicon, "keep", keep)
    monkeypatch.setattr("nadare.core.launchgate.play", lambda b, **k: 0)
    assert app._launch_backend(object(), "box") == 0
    assert seen in ([], [None])
