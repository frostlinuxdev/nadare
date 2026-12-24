# SPDX-License-Identifier: GPL-3.0-or-later
"""Hiding or showing Settings rows lays the form out again at the right height.

QFormLayout keeps the height-for-width row heights it worked out before a row was
hidden or shown, while the window width stays the same. A row whose wrapped text
needs more height than its widest line (the Wine prefix row of an installed game:
hint, lock note, Move buttons) then got too little and its parts overlapped, after
"Show advanced options" was ticked and unticked, until the window was resized.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

try:
    from PyQt6.QtCore import QPoint, QRect, QThreadPool
    from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QWidget
except ImportError:  # pragma: no cover - environment without Qt
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).parent))
from _parts_patch import patch_everywhere  # noqa: E402

from nadare.core.config import Config  # noqa: E402
from nadare.gui import settings as settings_mod  # noqa: E402
from nadare.gui.settings import SettingsPage  # noqa: E402
from nadare.gui.theme import apply_theme  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


def _settle(qapp) -> None:
    QThreadPool.globalInstance().waitForDone(5000)
    for _ in range(8):
        qapp.processEvents()


@pytest.fixture
def page(tmp_path, qapp, monkeypatch):
    installed = SimpleNamespace(status=lambda: SimpleNamespace(state="installed"))
    patch_everywhere(monkeypatch, settings_mod, "create_backend", lambda profile, config: installed)
    (tmp_path / "pfx").mkdir()
    config = Config.load(tmp_path / "config.json")
    config.add_profile("g", backend="wine", title="G", prefix=str(tmp_path / "pfx"))
    page = SettingsPage()
    page.load(config, "g")
    page.resize(950, 900)
    page.show()
    _settle(qapp)
    for i in range(page.tabs.count()):
        if page.tabs.widget(i).isAncestorOf(page._prefix_lock_note):
            page.tabs.setCurrentIndex(i)
    _settle(qapp)
    yield page
    page.hide()
    page.deleteLater()
    qapp.processEvents()


def _prefix_row(page: SettingsPage) -> QWidget:
    return page._prefix_lock_note.parentWidget()


def _overlaps(row: QWidget) -> list[str]:
    shown = [
        w
        for w in row.findChildren((QLabel, QPushButton))
        if w.isVisible() and w.width() > 0 and w.height() > 0
    ]
    rects = [(w, QRect(w.mapTo(row, QPoint(0, 0)), w.size())) for w in shown]
    bad = []
    for i, (a, ra) in enumerate(rects):
        for b, rb in rects[i + 1 :]:
            if ra.intersects(rb):
                bad.append(f"{a.text()[:30]!r} / {b.text()[:30]!r}")
    return bad


def _check(page: SettingsPage, qapp) -> None:
    _settle(qapp)
    row = _prefix_row(page)
    assert page._prefix_lock_note.isVisible(), "an installed game shows the lock note"
    needs = row.layout().totalHeightForWidth(row.width())
    assert row.height() >= needs, f"prefix row is {row.height()} px high, needs {needs}"
    assert _overlaps(row) == []


def test_the_prefix_row_starts_at_its_full_height(page, qapp):
    _check(page, qapp)


def test_toggling_advanced_options_keeps_the_prefix_row_whole(page, qapp):
    for checked in (True, False, True, False):
        page.show_advanced.setChecked(checked)
        _check(page, qapp)


@pytest.fixture
def themed(restyle_safe):
    """Nadare's own look, which every user has; the bare page has other sizes."""
    old_font, old_sheet = restyle_safe.font(), restyle_safe.styleSheet()
    apply_theme(restyle_safe)
    yield
    restyle_safe.setFont(old_font)
    restyle_safe.setStyleSheet(old_sheet)


# 800 is the smallest window without the rail; from 1000 on the list of cards takes its share.
@pytest.mark.parametrize("width", [800, 950, 999, 1000, 1400])
def test_advanced_options_are_whole_with_the_theme_on(themed, page, qapp, width):
    page.resize(width, 900)
    for checked in (True, False, True):
        page.show_advanced.setChecked(checked)
        _check(page, qapp)
        area = page.tabs.currentWidget()
        assert area.widget().width() <= area.viewport().width(), "the page is cut off at the right"


@pytest.mark.parametrize("width", [800, 1000, 1100])
def test_large_text_keeps_the_prefix_row_whole(restyle_safe, page, qapp, width):
    old = restyle_safe.font()
    font = restyle_safe.font()
    font.setPointSizeF(font.pointSizeF() * 1.6)
    restyle_safe.setFont(font)
    try:
        page.resize(width, 900)
        for checked in (True, False, True, False):
            page.show_advanced.setChecked(checked)
            _check(page, qapp)
    finally:
        restyle_safe.setFont(old)


def test_a_search_and_clearing_it_keeps_the_prefix_row_whole(page, qapp):
    page.search.setText("prefix")
    _check(page, qapp)
    page.search.setText("")
    _check(page, qapp)
