# SPDX-License-Identifier: GPL-3.0-or-later
"""Every dialog can be read, and its buttons, order and headings follow one pattern."""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - skipped only when PyQt6 is missing
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QColor, QPixmap
    from PyQt6.QtWidgets import QLabel, QPushButton, QWidget
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from test_dialogs_layout_1811 import _build_resizable_dialog, _build_scroll_dialog

from nadare.core import backends
from nadare.gui.game_view_parts.shared import _QrPanel
from nadare.gui.nm_paste import NetmarblePasteDialog
from nadare.gui.notice import AccountNoticeDialog, HoldDialog
from nadare.gui.quick_install import QuickInstallDialog
from nadare.gui.runners_dialog import RunnerDownload

pytest_plugins = ("test_install_dialogs_layout",)

NOTICE = str(backends.get("direct-dna").account_notice)


def _luminance(color: QColor) -> float:
    def channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(color.redF())
        + 0.7152 * channel(color.greenF())
        + 0.0722 * channel(color.blueF())
    )


def _contrast(one: QColor, two: QColor) -> float:
    high, low = sorted((_luminance(one), _luminance(two)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _show(qapp, dialog):
    dialog.show()
    qapp.processEvents()
    return dialog


@pytest.fixture
def shown(qapp, text_size_env):
    text_size_env(13)
    opened = []

    def show(dialog):
        opened.append(dialog)
        return _show(qapp, dialog)

    yield show
    for dialog in opened:
        dialog.close()
        dialog.deleteLater()
    qapp.processEvents()


def _painted_contrast(browser) -> float:
    """The strongest contrast painted in the box: its text against its background."""
    image = browser.viewport().grab().toImage()
    ground = image.pixelColor(image.width() - 3, image.height() - 3)
    return max(
        _contrast(image.pixelColor(x, y), ground)
        for y in range(0, min(60, image.height()))
        for x in range(0, min(200, image.width()))
    )


@pytest.mark.parametrize(
    "html",
    [
        "<h3>Terms of Service</h3><p>Sample terms text.</p>",
        '<h3 style="color:#000">Terms of Service</h3><p style="color:#222">Sample terms.</p>',
        '<h3><a href="https://example.invalid">Terms of Service</a></h3>',
    ],
)
def test_the_terms_can_be_read(tmp_path, monkeypatch, shown, html):
    """The page comes from the publisher, written for white paper, colours and all."""
    dialog, _buttons, text = _build_resizable_dialog("terms", tmp_path, monkeypatch)
    text.setHtml(html)
    shown(dialog)
    assert _painted_contrast(text) >= 5


@pytest.mark.parametrize("kind", ["account", "hold"])
def test_a_notice_is_set_in_whole_lines(shown, kind):
    """The notices are written with fixed line ends, which must not break the wrapped text."""
    dialog = (
        AccountNoticeDialog(NOTICE)
        if kind == "account"
        else HoldDialog(SimpleNamespace(reason=NOTICE, link=""))
    )
    shown(dialog)
    label = dialog.notice_label if kind == "account" else dialog.reason_label
    assert label.text().split() == NOTICE.split()
    assert all("\n" not in block for block in label.text().split("\n\n"))


def _dialogs(tmp_path, monkeypatch):
    names = ("add_game", "found_copies", "library_picker", "userns")
    for name in names:
        folder = tmp_path / name
        folder.mkdir()
        yield name, _build_scroll_dialog(name, folder, monkeypatch)[0]
    folder = tmp_path / "terms"
    folder.mkdir()
    yield "terms", _build_resizable_dialog("terms", folder, monkeypatch)[0]
    yield "account_notice", AccountNoticeDialog(NOTICE)
    yield "runner_download", RunnerDownload()
    yield "netmarble", NetmarblePasteDialog("https://example.invalid", lambda _address: None)
    yield (
        "quick_install",
        QuickInstallDialog("Game", notice=NOTICE, describe=lambda _chosen: ("/g", "1 GiB", "")),
    )


def test_the_main_button_is_blue_and_comes_after_cancel(tmp_path, monkeypatch, shown):
    for name, dialog in _dialogs(tmp_path, monkeypatch):
        shown(dialog)
        buttons = [b for b in dialog.findChildren(QPushButton) if b.isVisible()]
        main = [b for b in buttons if b.objectName() == "Primary"]
        assert len(main) == 1, (name, [(b.text(), b.objectName()) for b in buttons])
        cancel = next((b for b in buttons if b.text().replace("&", "") == "Cancel"), None)
        if cancel is not None:
            left = cancel.mapTo(dialog, QPoint(0, 0)).x()
            assert left < main[0].mapTo(dialog, QPoint(0, 0)).x(), name


def test_every_dialog_has_a_heading(tmp_path, monkeypatch, shown):
    dialogs = [*_dialogs(tmp_path, monkeypatch)]
    dialogs.append(("hold", HoldDialog(SimpleNamespace(reason=NOTICE, link=""))))
    for name, dialog in dialogs:
        shown(dialog)
        titles = [
            label
            for label in dialog.findChildren(QLabel)
            if label.objectName() == "Title" and label.isVisible()
        ]
        assert titles, name
        margins = dialog.layout().contentsMargins()
        assert (margins.left(), margins.top()) == (22, 20), name


def test_a_tick_box_lines_up_with_its_row(tmp_path, monkeypatch, shown):
    dialog = shown(_build_scroll_dialog("profile_folders", tmp_path, monkeypatch)[0])
    openers = [b for b in dialog.findChildren(QPushButton) if b.text() == "Open"]
    assert len(openers) == len(dialog.boxes)
    for box, opener in zip(dialog.boxes, openers, strict=True):
        tick = box.checkbox.mapTo(dialog, box.checkbox.rect().center()).y()
        assert abs(tick - opener.mapTo(dialog, opener.rect().center()).y()) <= 2


def test_the_runner_download_shows_no_bar_before_it_starts(shown):
    dialog = shown(RunnerDownload())
    assert not dialog.progress.isVisible()


@pytest.mark.parametrize("text", [13, 20])
def test_the_sign_in_code_fits_a_small_page(qapp, text_size_env, text):
    """The whole card stays on the page: the code gets smaller, and grows back."""
    text_size_env(text)
    page = QWidget()
    panel = _QrPanel(page)
    code = QPixmap(panel.QR_SIZE, panel.QR_SIZE)
    code.fill(QColor("white"))
    panel.show_code(code)
    panel.remember.setVisible(True)
    try:
        for size in ((800, 560), (1200, 900), (800, 560)):
            page.resize(*size)
            page.show()
            panel.show()
            panel.reposition()
            qapp.processEvents()
            assert page.rect().contains(panel.geometry()), size
            assert panel.height() >= panel.minimumSizeHint().height(), size
            assert panel.label.pixmap().width() >= 200
            if size[1] == 900:
                assert panel.label.pixmap().width() == panel.QR_SIZE
    finally:
        page.close()
        page.deleteLater()
        qapp.processEvents()
