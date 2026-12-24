# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 8: ``nadare.core`` does not import PyQt6.

Image decoding/encoding (artwork, shortcut icons) and the sleep/idle inhibitor's D-Bus calls
go through small hooks in core; the Qt implementations live in ``nadare.qtbridge`` and are
installed once by :func:`nadare.app.run_cli`, which both the CLI and the GUI go through.
"""

from __future__ import annotations

import ast
import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from nadare.core import artwork, gameicons, imagecodec, inhibit

CORE = Path(__file__).resolve().parents[1] / "src" / "nadare" / "core"


def _qt_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "PyQt6"]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "PyQt6":
            found.append(node.module or "")
    return found


def test_no_core_module_imports_pyqt6():
    offenders = {
        str(p.relative_to(CORE)): names
        for p in sorted(CORE.rglob("*.py"))
        if (names := _qt_imports(p))
    }
    assert offenders == {}


@pytest.fixture
def no_codec(monkeypatch):
    monkeypatch.setattr(imagecodec, "_codec", None)


@pytest.fixture
def no_inhibitors(monkeypatch):
    monkeypatch.setattr(inhibit, "_providers", [])


def test_without_a_codec_images_are_recognised_by_their_signature(no_codec):
    assert artwork._is_image(b"\x89PNG\r\n\x1a\n....") is True
    assert artwork._is_image(b"<html>an error page</html>") is False


def test_without_a_codec_nothing_is_recoded(no_codec):
    assert artwork._recode_webp(b"\x89PNGdata", "png") == (b"\x89PNGdata", "png")


def test_without_a_codec_there_is_no_shortcut_icon(no_codec, tmp_path):
    source = tmp_path / "cover.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert gameicons._render(source) is None


class _FakeCodec:
    def __init__(self) -> None:
        self.closed = False
        self.calls: list[str] = []

    def is_image(self, data: bytes) -> bool:
        self.calls.append("is_image")
        return data == b"good"

    def to_webp(self, data: bytes, quality: int) -> bytes | None:
        self.calls.append(f"to_webp:{quality}")
        return b"w"

    def square_png(self, source: Path, size: int) -> bytes | None:
        self.calls.append(f"square_png:{size}")
        return b"png"

    def to_png(self, data: bytes) -> bytes | None:
        self.calls.append("to_png")
        return b"p"

    def close(self, timeout: float) -> bool:
        self.closed = True
        return True


def test_a_registered_codec_does_the_image_work(monkeypatch, tmp_path):
    codec = _FakeCodec()
    monkeypatch.setattr(imagecodec, "_codec", None)
    imagecodec.register(codec)
    assert artwork._is_image(b"good") is True
    assert artwork._is_image(b"\x89PNG\r\n\x1a\n") is False  # the codec decides, not the bytes
    assert artwork._recode_webp(b"a much longer png body", "png") == (b"w", "webp")
    assert gameicons._render(tmp_path / "x.png") == b"png"
    assert codec.calls == [
        "is_image",
        "is_image",
        f"to_webp:{artwork.WEBP_QUALITY}",
        f"square_png:{gameicons.SIZE}",
    ]


def test_steam_grid_png_goes_through_the_codec(monkeypatch):
    codec = _FakeCodec()
    monkeypatch.setattr(imagecodec, "_codec", None)
    imagecodec.register(codec)
    assert artwork.to_png(b"webp bytes") == b"p"
    assert codec.calls == ["to_png"]


def test_without_a_codec_there_is_no_png(no_codec):
    assert artwork.to_png(b"webp bytes") is None


def test_a_codec_that_raises_does_not_break_the_caller(monkeypatch, tmp_path):
    class Broken(_FakeCodec):
        def is_image(self, data):
            raise RuntimeError("odd image")

        def to_webp(self, data, quality):
            raise RuntimeError("odd image")

        def square_png(self, source, size):
            raise RuntimeError("odd image")

    monkeypatch.setattr(imagecodec, "_codec", Broken())
    assert artwork._is_image(b"\x89PNG\r\n\x1a\n") is False
    assert artwork._recode_webp(b"\x89PNGdata", "png") == (b"\x89PNGdata", "png")
    assert gameicons._render(tmp_path / "x.png") is None


def test_closing_without_a_codec_is_fine(no_codec):
    assert imagecodec.close(timeout=0.1) is True
    assert imagecodec.closed() is False


# ---- the Qt codec (nadare.qtbridge) keeps #1062's exit gate ----


@pytest.fixture
def qt_codec(monkeypatch):
    pytest.importorskip("PyQt6.QtGui")
    from nadare.qtbridge import images

    codec = images.QtImageCodec()
    monkeypatch.setattr(imagecodec, "_codec", codec)
    return codec


def _png() -> bytes:
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtGui import QColor, QImage

    image = QImage(256, 256, QImage.Format.Format_RGB32)
    image.fill(QColor(30, 60, 90))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    return bytes(data)


def test_the_qt_codec_decodes_recodes_and_squares(qt_codec, tmp_path):
    from PyQt6.QtGui import QImage

    png = _png()
    assert artwork._is_image(png) is True
    assert artwork._is_image(b"\x89PNG\r\n\x1a\nbroken") is False
    encoded, ext = artwork._recode_webp(png, "png")
    assert ext == "webp" and encoded[8:12] == b"WEBP"
    source = tmp_path / "cover.png"
    source.write_bytes(png)
    icon = QImage.fromData(gameicons._render(source))
    assert (icon.width(), icon.height()) == (gameicons.SIZE, gameicons.SIZE)


def test_after_closing_the_qt_codec_falls_back_to_signatures(qt_codec):
    png = _png()
    assert imagecodec.close() is True
    assert imagecodec.closed() is True
    assert artwork._recode_webp(png, "png") == (png, "png")
    assert artwork._is_image(png) is True
    assert artwork._is_image(b"<html>nope</html>") is False


def test_closing_the_qt_codec_waits_for_an_encode_in_progress(qt_codec):
    entered = threading.Event()
    done: list[float] = []

    def slow_encode():
        with qt_codec.gate():
            entered.set()
            time.sleep(0.4)
            done.append(time.monotonic())

    worker = threading.Thread(target=slow_encode)
    worker.start()
    assert entered.wait(2)
    assert imagecodec.close(timeout=5) is True
    closed_at = time.monotonic()
    worker.join()
    assert done and done[0] <= closed_at


# ---- inhibit providers ----


def test_without_providers_hold_is_a_no_op(no_inhibitors):
    handle = inhibit.hold("Playing")
    assert handle.backend is None
    handle.release()
    handle.release()


def test_providers_are_tried_in_order_and_the_first_handle_wins(no_inhibitors):
    tried: list[str] = []
    released: list[str] = []

    def refuses(reason, screen):
        tried.append("portal")
        return None

    def grants(reason, screen):
        tried.append(f"login1:{reason}")
        return inhibit.InhibitHandle(lambda: released.append("login1"), backend="login1")

    def never(reason, screen):
        tried.append("never")
        return None

    for provider in (refuses, grants, never):
        inhibit.register(provider)
    handle = inhibit.hold("Playing X")
    assert handle.backend == "login1"
    assert tried == ["portal", "login1:Playing X"]
    handle.release()
    assert released == ["login1"]


def test_a_provider_that_raises_is_skipped(no_inhibitors):
    def boom(reason, screen):
        raise RuntimeError("bus gone")

    inhibit.register(boom)
    assert inhibit.hold("x").backend is None


# ---- installation ----


def test_qtbridge_install_registers_both_once(monkeypatch):
    pytest.importorskip("PyQt6.QtGui")
    from nadare import qtbridge

    monkeypatch.setattr(imagecodec, "_codec", None)
    monkeypatch.setattr(inhibit, "_providers", [])
    monkeypatch.setattr(qtbridge, "_installed", False)
    qtbridge.install()
    qtbridge.install()
    assert type(imagecodec.current()).__name__ == "QtImageCodec"
    assert [p.__name__ for p in inhibit._providers] == ["hold_portal", "hold_login1"]


def test_run_cli_installs_the_qt_bridge(monkeypatch, capsys):
    from nadare import app, qtbridge

    calls: list[int] = []
    monkeypatch.setattr(qtbridge, "install", lambda: calls.append(1))
    with pytest.raises(SystemExit):
        app.run_cli(["--version"])
    assert calls == [1]
