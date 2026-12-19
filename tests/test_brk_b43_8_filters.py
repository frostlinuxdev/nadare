# SPDX-License-Identifier: GPL-3.0-or-later
import pytest

from nadare.gui.logs_dialog import LogsDialog
from nadare.gui.theme import stylesheet


@pytest.mark.parametrize("size", [(720, 440), None])
@pytest.mark.parametrize("mode", ["summary", "detailed"])
def test_filter_widths(qapp, tmp_path, size, mode):
    dialog = LogsDialog(["nte"], profile="nte", directory=tmp_path, follow=False)
    dialog.setStyleSheet(stylesheet())
    dialog._set_mode(mode)
    if size:
        dialog.resize(*size)
    dialog.show()
    qapp.processEvents()
    try:
        assert dialog.redact_box.isVisible()
        assert dialog.verbose_box.isVisible() == (mode == "detailed")
        if size:
            assert dialog.width() == size[0]
        chips = [
            *dialog.level_chips.values(),
            *dialog.source_chips.values(),
            dialog.redact_box,
            dialog.verbose_box,
        ]
        for chip in chips:
            if chip.isVisible():
                assert chip.width() >= chip.sizeHint().width(), chip.text()
                assert chip.geometry().right() < dialog.width()
                assert chip.geometry().bottom() < dialog.tree.y()
    finally:
        dialog.close()
