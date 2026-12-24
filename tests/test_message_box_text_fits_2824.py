# SPDX-License-Identifier: GPL-3.0-or-later
"""#2824: a message box leaves room for text that is drawn wider than it was measured.

The likely cause is that Qt measures the label before the box is on its screen, and the same font
can come out slightly wider at another scale. The clipping was not reproduced offscreen, so this
checks the spare room, not the cause.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtGui import QFontMetricsF  # noqa: E402
from PyQt6.QtWidgets import QLabel, QMessageBox  # noqa: E402

from nadare.gui import theme  # noqa: E402

# These tests restyle the whole app: end earlier tests' windows first (#1024).
pytestmark = pytest.mark.usefixtures("restyle_safe")


@pytest.mark.parametrize(
    "text",
    [
        "Could not save config: x",
        "Not enough disk space on /home: need 30 GiB, 18 GiB free",
        "Snowbreak: the game is running (stop it first); nothing was deleted",
    ],
)
def test_the_label_is_wider_than_its_text(qapp, text):
    theme.apply_theme(qapp)
    box = QMessageBox(QMessageBox.Icon.Warning, "Remove game", text)
    try:
        box.ensurePolished()
        label = next(x for x in box.findChildren(QLabel) if x.text() == text)
        label.ensurePolished()
        label.setWordWrap(False)
        drawn = QFontMetricsF(label.font()).horizontalAdvance(text)
        assert label.sizeHint().width() >= drawn * 1.03
    finally:
        box.deleteLater()
