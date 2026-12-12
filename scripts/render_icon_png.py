# SPDX-License-Identifier: GPL-3.0-or-later
"""Render an SVG icon to a square PNG with PyQt6's QtSvg (#2355).

The AppImage catalog uses .DirIcon as the thumbnail and its lint warns unless it is a PNG.
PyQt6 is already in the build set, so this needs no extra tool on the build host.

Usage: python scripts/render_icon_png.py SVG PNG [SIZE]   (SIZE defaults to 256)
"""

from __future__ import annotations

import os
import sys


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 4):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    svg, png = argv[1], argv[2]
    size = int(argv[3]) if len(argv) == 4 else 256
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QGuiApplication, QImage, QPainter
    from PyQt6.QtSvg import QSvgRenderer

    app = QGuiApplication.instance() or QGuiApplication([argv[0]])
    renderer = QSvgRenderer(svg)
    if not renderer.isValid():
        print(f"render_icon_png: cannot read {svg}", file=sys.stderr)
        return 1
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    renderer.render(painter)
    painter.end()
    if not image.save(png, "PNG"):
        print(f"render_icon_png: cannot write {png}", file=sys.stderr)
        return 1
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
