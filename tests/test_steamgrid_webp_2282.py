# SPDX-License-Identifier: GPL-3.0-or-later
"""#2282 (Gaming Mode rig): the cover cache is WebP, which Steam's grid does not read.

``steamgrid`` used to skip every non-PNG/JPEG source, so a Steam shortcut got no grid art
at all. A WebP (or GIF/BMP) source is now converted to PNG on the way into the grid folder;
a PNG or JPEG is still copied as it is.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nadare.core import steamgrid

pytest.importorskip("PyQt6.QtGui")

APPID = 3396297641
#: A 1x1 GIF (this Qt reads GIF but cannot write it).
GIF_1X1 = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00"
    b"\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


def _encoded(fmt: str, width: int = 64, height: int = 48) -> bytes:
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtGui import QColor, QImage

    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(30, 60, 200, 255))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, fmt):
        pytest.skip(f"this Qt cannot write {fmt}")
    return bytes(data)


def _vdf(tmp_path: Path) -> Path:
    path = tmp_path / "userdata" / "42" / "config" / "shortcuts.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _art(tmp_path: Path, name: str, data: bytes) -> Path:
    folder = tmp_path / "covers"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _decoded(path: Path) -> tuple[int, int, int]:
    from PyQt6.QtGui import QImage

    image = QImage.fromData(path.read_bytes())
    assert not image.isNull()
    return image.width(), image.height(), image.pixelColor(10, 10).blue()


def test_webp_art_becomes_png_grid_files(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    webp = _encoded("WEBP")
    art = {
        "cover": _art(tmp_path, "cover.webp", webp),
        "hero": _art(tmp_path, "hero.webp", webp),
        "logo": _art(tmp_path, "logo.webp", webp),
    }

    written = steamgrid.write_grid(vdf, APPID, art)

    grid = vdf.parent / "grid"
    names = [f"{APPID}p.png", f"{APPID}_hero.png", f"{APPID}_logo.png", f"{APPID}.png"]
    assert written == [grid / name for name in names]
    for name in names:
        data = (grid / name).read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n"), name
        width, height, blue = _decoded(grid / name)
        assert (width, height) == (64, 48) and abs(blue - 200) <= 3  # WebP is lossy
    assert not list(grid.glob("*.webp"))


def test_converted_files_are_owned_and_removed_like_copied_ones(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    cover = _art(tmp_path, "cover.webp", _encoded("WEBP"))
    grid = vdf.parent / "grid"

    steamgrid.write_grid(vdf, APPID, {"cover": cover})
    png = grid / f"{APPID}p.png"
    marker_path = steamgrid._marker_path(grid, APPID)  # noqa: SLF001
    recorded = steamgrid._marker(grid, APPID)  # noqa: SLF001
    assert recorded == {png.name: hashlib.sha256(png.read_bytes()).hexdigest()}
    before = marker_path.read_bytes()

    steamgrid.write_grid(vdf, APPID, {"cover": cover})  # the same art again: still ours
    assert marker_path.read_bytes() == before
    assert steamgrid.remove_grid(vdf, APPID) == [png]
    assert not png.exists()


def test_png_and_jpeg_are_still_copied_as_they_are(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    png = _encoded("PNG")
    jpeg = _encoded("JPEG")
    art = {
        "cover": _art(tmp_path, "cover.png", png),
        "hero": _art(tmp_path, "hero.jpg", jpeg),
        "logo": _art(tmp_path, "logo.webp", _encoded("WEBP")),
    }

    steamgrid.write_grid(vdf, APPID, art)

    grid = vdf.parent / "grid"
    assert (grid / f"{APPID}p.png").read_bytes() == png
    assert (grid / f"{APPID}_hero.jpg").read_bytes() == jpeg
    assert (grid / f"{APPID}.jpg").read_bytes() == jpeg
    assert (grid / f"{APPID}_logo.png").read_bytes().startswith(b"\x89PNG")


def test_gif_and_bmp_are_converted_too(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    art = {
        "cover": _art(tmp_path, "cover.gif", GIF_1X1),
        "logo": _art(tmp_path, "logo.bmp", _encoded("BMP")),
    }

    steamgrid.write_grid(vdf, APPID, art)

    grid = vdf.parent / "grid"
    assert (grid / f"{APPID}p.png").read_bytes().startswith(b"\x89PNG")
    assert (grid / f"{APPID}_logo.png").read_bytes().startswith(b"\x89PNG")


def test_a_broken_webp_writes_nothing(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)

    assert steamgrid.write_grid(vdf, APPID, {"cover": _art(tmp_path, "c.webp", b"no")}) == []
    assert not (vdf.parent / "grid" / f"{APPID}p.png").exists()


def test_a_users_own_png_is_not_replaced_by_a_converted_webp(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)
    grid = vdf.parent / "grid"
    grid.mkdir(parents=True)
    mine = grid / f"{APPID}p.png"
    mine.write_bytes(b"my own cover")

    steamgrid.write_grid(vdf, APPID, {"cover": _art(tmp_path, "cover.webp", _encoded("WEBP"))})

    assert mine.read_bytes() == b"my own cover"


def test_a_format_steam_and_nadare_cannot_use_is_still_skipped(tmp_path: Path) -> None:
    vdf = _vdf(tmp_path)

    assert steamgrid.write_grid(vdf, APPID, {"cover": _art(tmp_path, "c.svg", b"<svg/>")}) == []
