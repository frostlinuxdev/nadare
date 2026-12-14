# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game page: hero header, status, the one primary action, progress and log.

This widget renders state and forwards user intent as signals; it never calls a
backend itself. The main window owns the :class:`BackendController` and wires
those signals to workers.
"""

from __future__ import annotations

import html
import re
import time as time  # noqa: E402, F401
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QVBoxLayout,
    QWidget,
)

# Names that tests and callers reach through this module; the code using them moved to
# game_view_parts/ (#1248). Re-exported so ``game_view.X`` is the same object.
from PyQt6.QtWidgets import QMessageBox as QMessageBox  # noqa: E402, F401

from ..core import safetycheck
from ..core.backends import (
    Status,
    install_choice_label,
    page_notice,
    page_summary,
)
from ..core.eta import EtaEstimator, SpeedMeter
from ..core.news import CREDIT
from . import i18n
from .game_view_parts.busy import (
    _ANNOUNCED_ON_SUCCESS,
    _BUSY_STATES,
    _CANCEL_GRACE_S,
    _GAME_END_LINES,
    _LAUNCH_EXIT_GRACE_S,
    _PAUSED_TEXT,
    _RETRYABLE,
    _STATE_CHANGING,
    OPERATION_TITLES,
    BusyMixin,
    can_pause_kind,
    operation_title,
)
from .game_view_parts.console import (
    _LOG_COLORS,
    ConsoleMixin,
)
from .game_view_parts.known_issues import KnownIssueRow, KnownIssuesMixin
from .game_view_parts.news import (
    NewsMixin,
)
from .game_view_parts.qr import (
    QrMixin,
)
from .game_view_parts.shared import (
    _NEWS_THUMB_MAX_H,
    _PATCH_TIP,
    _PATCH_UPDATE_TIP,
    _QR_SCAN_HINT,
    _REMEMBER_TEXT,
    _REMEMBER_TIP,
    _SANDBOX_TIP,
    ElidedLabel,
    NewsCard,
    OneLineLabel,
    _format_news_date,
    _make_keyboard_link,
    _QrPanel,
    _ThumbnailLabel,
)
from .game_view_parts.status import (
    PRIMARY_LABELS,
    StatusMixin,
    _version_text,
)
from .game_view_parts.switches import (
    SwitchesMixin,
)
from .images import ImageLoader
from .library import FlowLayout, backend_label, profile_art_candidates, profile_title
from .links import open_external
from .theme import cover_pixmap, set_state_property

#: Backends whose label ("Steam game", "Wine / Proton game") adds nothing on the game page.
_SELF_EVIDENT_BACKENDS = frozenset({"steam", "wine"})


@dataclass
class GameSnapshot:
    """Last rendered state for one profile, replayed instantly on a switch."""

    status: Status | None = None
    news: Any = None
    media: dict | None = None
    qr: str | None = None


#: Operation banner height (px).
_BANNER_H = 110

#: The backing behind the header's small lines over key art (#2427): dark enough that the
#: meta line and the notice read on the brightest art, painted only behind those lines.
HERO_BACKING = QColor(10, 14, 22, 215)
#: Link colour in the hero notice; the palette's link blue is too dark on the backing (#2427).
HERO_LINK = "#8fbcff"
_BACKING_PAD_X, _BACKING_PAD_Y = 7, 2


class HeroCard(QFrame):
    """The game hero panel: an optional full-bleed image under a dark gradient.

    The gradient runs left-to-right so the title and primary button (which sit
    in the left column) stay readable over busy official key art.  Without an
    image it paints exactly like the plain ``Hero`` card.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Hero")
        self._source: QPixmap | None = None
        #: ``(source key, width, height)`` and the cropped pixmap painted for it.
        self._cropped_key: tuple[int, int, int] | None = None
        self._cropped: QPixmap | None = None
        #: Labels painted over the art that get a dark backing (#2427).
        self._backed: list[QWidget] = []

    def set_backed(self, widgets: list[QWidget]) -> None:
        """Paint a dark backing behind ``widgets`` whenever they show text over the art."""
        self._backed = list(widgets)
        for widget in self._backed:
            widget.installEventFilter(self)
        self.update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt naming
        if event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.Move,
            QEvent.Type.Resize,
        ):
            self._art_changed()
        return super().eventFilter(watched, event)

    def _art_changed(self) -> None:
        self.update()
        if isinstance(self.parentWidget(), _GamePage):
            self.parentWidget().update()

    def set_source(self, source: QPixmap | None) -> None:
        self._source = source if (source is not None and not source.isNull()) else None
        self._cropped_key = None
        self._cropped = None
        self.update()
        if isinstance(self.parentWidget(), _GamePage):
            self.parentWidget().update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        """The height the layout needs at the current width, never less.

        The page keeps the hero at its size hint (a Maximum policy: spare height goes
        to the page below), so a hint that ignored button wrapping squeezed the copy
        column on a narrow page and the Sandbox switch drew over "Report a problem"
        (b29, Strinova installing). The card's height depends on its width: ask the
        layout for it.
        """
        hint = super().sizeHint()
        if self.width() > 0:
            needed = self.heightForWidth(self.width())
            if needed > hint.height():
                return QSize(hint.width(), needed)
        return hint

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Ask for a new height when the width changes.

        The height the card needs depends on how the buttons wrap, and the page keeps the
        card at its size hint. A hint reserved at the old width leaves a narrow page with
        the switches over the buttons, and a wide one with a bloated card.
        """
        super().resizeEvent(event)
        self.updateGeometry()

    def _background_height(self) -> int:
        page = self.parentWidget()
        if isinstance(page, _GamePage) and page.extends_art():
            bottom = page.layout().contentsMargins().bottom()
            return max(self.height(), page.height() - self.y() - bottom)
        return self.height()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        painter = QPainter(self)
        self._paint_background(painter)
        painter.end()

    def _paint_background(self, painter: QPainter) -> None:
        if self._source is None:
            return
        width, height = self.width(), self._background_height()
        if width <= 1 or height <= 1:
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, width, height), 16, 16)
        painter.setClipPath(path)
        key = (self._source.cacheKey(), width, height)
        if self._cropped is None or self._cropped_key != key:
            scaled = self._source.scaled(
                width,
                height,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = max(0, (scaled.width() - width) // 2)
            y = max(0, (scaled.height() - height) // 2)
            self._cropped = scaled.copy(x, y, width, height)
            self._cropped_key = key
        painter.drawPixmap(0, 0, self._cropped)
        # Three scrims, the way the official launchers treat key art: a corner wash that keeps
        # the left column readable without flattening the whole picture, a foot band under the
        # action row, and a light top band under the header buttons. The art stays the subject.
        wash = QLinearGradient(0, height, width * 0.82, 0)
        wash.setColorAt(0.0, QColor(6, 8, 12, 236))
        wash.setColorAt(0.42, QColor(6, 8, 12, 168))
        wash.setColorAt(1.0, QColor(6, 8, 12, 0))
        painter.fillRect(0, 0, width, height, wash)
        foot = QLinearGradient(0, height * 0.6, 0, height)
        foot.setColorAt(0.0, QColor(6, 8, 12, 0))
        foot.setColorAt(1.0, QColor(6, 8, 12, 196))
        painter.fillRect(0, 0, width, height, foot)
        top = QLinearGradient(0, 0, 0, 96)
        top.setColorAt(0.0, QColor(6, 8, 12, 130))
        top.setColorAt(1.0, QColor(6, 8, 12, 0))
        painter.fillRect(0, 0, width, height, top)
        self._paint_backings(painter)
        painter.setPen(QPen(QColor(255, 255, 255, 26), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(0.5, 0.5, width - 1, height - 1), 15.5, 15.5)

    def _paint_backings(self, painter: QPainter) -> None:
        """A dark band under each line of backed labels that show text (#2427).

        The scrims fade out toward the top right, where the meta line and the notice run, so
        on bright art those lines nearly vanished. Labels on one line share one band, so the
        meta line reads as one strip, not a row of boxes of different heights.
        """
        bands: list[QRectF] = []
        for widget in self._backed:
            if not widget.isVisibleTo(self) or not getattr(widget, "text", lambda: "x")():
                continue
            origin = widget.mapTo(self, QPoint(0, 0))
            rect = QRectF(
                origin.x() - _BACKING_PAD_X,
                origin.y() - _BACKING_PAD_Y,
                widget.width() + 2 * _BACKING_PAD_X,
                widget.height() + 2 * _BACKING_PAD_Y,
            )
            for i, band in enumerate(bands):
                if rect.top() < band.bottom() and band.top() < rect.bottom():
                    bands[i] = band.united(rect)
                    break
            else:
                bands.append(rect)
        for band in bands:
            shape = QPainterPath()
            shape.addRoundedRect(band, 8, 8)
            painter.fillPath(shape, HERO_BACKING)


class _GamePage(QWidget):
    """Continue the hero's painting into spare space without stretching its layout."""

    def __init__(self, view: GameView) -> None:
        super().__init__()
        self._view = view
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    def extends_art(self) -> bool:
        return hasattr(self._view, "news_frame") and self._view.news_frame.isHidden()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        if not self.extends_art():
            return
        hero = self._view.hero
        painter = QPainter(self)
        painter.translate(hero.pos())
        hero._paint_background(painter)
        painter.end()


class _BannerCard(QLabel):
    """One clickable operation banner image, decoded off the GUI thread."""

    clicked = pyqtSignal(str)

    def __init__(
        self,
        image_path: str,
        url: str,
        parent: QWidget | None = None,
        loader: ImageLoader | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Banner")
        self._url = url
        if url:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(url)
            _make_keyboard_link(self, "QLabel#Banner", "Open the announcement in your browser")
        # A fixed placeholder keeps the strip from jumping while the decode runs.
        self.setFixedSize(round(_BANNER_H * 16 / 9), _BANNER_H)
        if loader is not None:
            loader.request([str(image_path)], 2000, _BANNER_H, self._apply, crop=False)
        else:
            self._apply(QPixmap(str(image_path)))

    def _apply(self, pixmap: QPixmap | None) -> None:
        try:
            if pixmap is None or pixmap.isNull():
                return
            width = max(1, round(pixmap.width() * _BANNER_H / max(1, pixmap.height())))
            self.setPixmap(
                pixmap.scaled(
                    width,
                    _BANNER_H,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            self.setFixedSize(width, _BANNER_H)
        except RuntimeError:
            return  # the card was removed by a fast profile switch

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if (
            self._url
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit(self._url)
        super().mouseReleaseEvent(event)


    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._url and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Space,
        ):
            self.clicked.emit(self._url)
            event.accept()
            return
        super().keyPressEvent(event)

class BannerStrip(QWidget):
    """A slim horizontally-scrolling strip of official operation banners."""

    clicked = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None, loader: ImageLoader | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BannerStrip")
        self._loader = loader
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("BannerScroll")
        self._scroll.setWidgetResizable(False)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(_BANNER_H + 14)
        container = QWidget()
        self._row = QHBoxLayout(container)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(10)
        self._scroll.setWidget(container)
        self._container = container
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)
        self.setVisible(False)

    def set_banners(self, banners: list[dict]) -> None:
        while self._row.count():
            item = self._row.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        for banner in banners or []:
            path = banner.get("image_path") if isinstance(banner, dict) else None
            if not path:
                continue
            card = _BannerCard(
                str(path), str(banner.get("url") or ""), self._container, self._loader
            )
            card.clicked.connect(self.clicked.emit)
            self._row.addWidget(card)
        self._container.adjustSize()
        self.setVisible(self._row.count() > 0)


def _text_shadow(label: QLabel) -> None:
    """A tight dark halo behind ``label``'s text, for text drawn over key art."""
    effect = QGraphicsDropShadowEffect(label)
    effect.setBlurRadius(10)
    effect.setOffset(0, 1)
    effect.setColor(QColor(0, 0, 0, 230))
    label.setGraphicsEffect(effect)


#: A run of text longer than this without a space gets break points (a pack file name).
_LONG_WORD = 28
_LONG_WORD_RE = re.compile(rf"\S{{{_LONG_WORD},}}")
_ZWSP = "\u200b"


def breakable(text: str) -> str:
    """``text`` with zero-width break points in long words, after ``_ - . /``.

    A word-wrapped label cannot break a word, so one long file name sets its minimum width
    and widens the whole page past the window (2026-11-20 user simulation).
    """

    def split(match: re.Match[str]) -> str:
        word = re.sub(r"([_\-./])", r"\1" + _ZWSP, match.group(0))
        # No separators at all: break every _LONG_WORD characters.
        return re.sub(rf"([^{_ZWSP}]{{{_LONG_WORD}}})(?=[^{_ZWSP}])", r"\1" + _ZWSP, word)

    return _LONG_WORD_RE.sub(split, text)


class _NotifyLabel(QLabel):
    """A label that says when its text changed, so the box around it can hide when empty."""

    text_changed = pyqtSignal()

    def setText(self, text: str) -> None:  # noqa: N802 - Qt override
        super().setText(breakable(text))
        self.text_changed.emit()

    def clear(self) -> None:
        super().clear()
        self.text_changed.emit()


#: Backwards-compatible alias for the old single-row widget name.
NewsRow = NewsCard


class GameView(
    BusyMixin,
    ConsoleMixin,
    KnownIssuesMixin,
    NewsMixin,
    QrMixin,
    StatusMixin,
    SwitchesMixin,
    QWidget,
):
    """The single-game launch page."""

    action_requested = pyqtSignal(str)  # operation name
    notice_preference_changed = pyqtSignal(bool)  # "How this game runs" opened or closed
    console_preference_changed = pyqtSignal(bool)  # the user pressed Show/Hide output
    cancel_requested = pyqtSignal()
    skip_step_requested = pyqtSignal()
    pause_requested = pyqtSignal()
    resume_requested = pyqtSignal()
    queue_next_requested = pyqtSignal()
    queue_now_requested = pyqtSignal()
    predownload_requested = pyqtSignal()
    predownload_cancel_requested = pyqtSignal()
    back_requested = pyqtSignal()
    settings_requested = pyqtSignal()
    move_requested = pyqtSignal(str)  # profile name
    remove_requested = pyqtSignal(str)  # profile name
    report_requested = pyqtSignal(str)
    found_copy_requested = pyqtSignal(str)  # profile name: use a copy found on disk (#1293)
    # profile, path: the user removed this empty folder, it is not a lost drive (#2368)
    removed_here_requested = pyqtSignal(str, str)
    steam_setup_requested = pyqtSignal()
    patch_toggled = pyqtSignal(str, bool)  # profile, on: the English patch switch (#1866)
    patch_update_requested = pyqtSignal(str)  # profile: update an outdated English patch
    language_requested = pyqtSignal(str, str)  # profile, Language choice ("ja", "tool:language")
    shortcut_requested = pyqtSignal(str, str)  # profile, shortcuts ACTIONS entry (#1759)
    remember_toggled = pyqtSignal(bool)  # the user ticked/unticked Remember me
    sandbox_toggled = pyqtSignal(bool)  # the user turned the Sandbox on or off
    page_option_toggled = pyqtSignal(str, bool)
    graphics_api_chosen = pyqtSignal(str)  # the Graphics API value picked on the page (#2219)
    safety_check_requested = pyqtSignal(str)  # profile name: run the manual check
    safety_dismissed = pyqtSignal(str)  # profile name: hide the compromise banner
    waiting_crash_reported = pyqtSignal(str)  # profile name: waiting-crash box was shown (#2268)

    #: Text shown under the login QR for each coarse auth state.
    _QR_HINTS = {
        "scan": _QR_SCAN_HINT,
        "waiting": "Waiting for you to approve the scan in the STOVE app…",
        "approved": "Approved — finishing login…",
        "expired": "QR code expired. Press Log in again to get a new one.",
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        self.images = ImageLoader(parent=self)
        self._profile = ""
        self._profile_data: dict[str, Any] = {}
        self._status: Status | None = None
        self._busy_op: str | None = None
        self._sandbox_supported = False
        self._sandbox_blocked = ""
        self._sandbox_ready = True
        #: Whether the running launch was started sandboxed (None when not running or unknown).
        self._sandbox_active: bool | None = None
        self._patch_applied = False  # what the install holds, as the window last read it
        self._patch_outdated = False  # applied archive hash differs from the current spec
        self._external_tools: tuple[Any, ...] = ()  # third-party tools this game offers
        self._external_state = "none"  # "none", "applied", "partial" or "undone"
        self._external_active = ""  # the tool whose state that is
        self._external_off: dict[str, str] = {}  # tools the index turned off, and why (#2060)
        self._language_choice = ""  # the Language entry the user picked, until it applies
        self._paused_op: str | None = None
        self._failed_op: str | None = None  # what RETRY runs again after a failure
        self._found_copy: str | None = None  # a folder the start-up check found (#1293)
        self._unfinished_removal: list[str] = []  # an Uninstall a crash cut short (r3b01 F1)
        self._busy_elsewhere = False  # another process holds this game's operation lock
        self._queue_waiting = False  # waits for an install slot (#770)
        #: True between a successful install/update/... and the status that
        #: follows it, so the stale status cannot offer the same action again.
        self._awaiting_status = False
        self._primary_grace_until = 0.0
        self._news_shown = False  # intended news visibility (hidden while busy)
        self._started_at = 0.0
        self._last_step_at = 0.0  # last phase step; play time is counted from it
        #: True after a download reached 100%, until the page reports its next phase.
        self._download_finished = False
        # OUTPUT starts folded (#993): it is noise unless something fails. The user's own
        # Show/Hide choice is kept for every game and operation (the window saves it).
        self._console_preference = False
        self._console_expanded = False
        self._last_done = ""  # the running operation's "done" line, said again when it ends
        self._last_sync = None  # (changed, unchanged) from the sync summary of the running op
        self._last_versions = None  # (old, new) from the running update's receipt
        self._last_line = ""  # the console's newest line, so a repeated check error shows once
        # Something the user asked for (a RETRY of a check) may fail with the same words again:
        # that failure is news and is shown (round 5).
        self.action_requested.connect(self._forget_last_line)
        self.news_columns = 1
        self._profile_seq = 0
        self._media_seq = 0
        self._predownload_version = ""
        self._predownload_ready = False
        self._predownload_running = False
        self._predownload_fraction: float | None = None

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("GameScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # The page height depends on its width (16:9 thumbnails, wrapped titles),
        # so an as-needed bar can flip on and off with each resize it causes and
        # recurse until the stack overflows. Always reserve the (transparent) track.
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        outer.addWidget(self.scroll)

        content = _GamePage(self)
        content.setObjectName("Page")
        self.scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setContentsMargins(32, 24, 32, 28)
        root.setSpacing(16)

        # ---- breadcrumb header --------------------------------------------
        header = QHBoxLayout()
        header.setSpacing(12)
        self.back = QPushButton("←  Library")
        self.back.setObjectName("GhostButton")
        self.back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.back)
        header.addStretch(1)
        self.settings = QPushButton("Settings")
        self.settings.setObjectName("GhostButton")
        self.settings.clicked.connect(self.settings_requested.emit)
        header.addWidget(self.settings)
        # Move and Remove used to be three levels down in Settings.
        self.more_button = QPushButton("\u22ef")
        self.more_button.setObjectName("GhostButton")
        self.more_button.setAccessibleName("More")
        self.more_button.setToolTip(
            i18n.tr("More: move or remove this game, add it to the app menu, the desktop or Steam")
        )
        self.more_menu = QMenu(self.more_button)
        self.more_menu.addAction("Move game…").triggered.connect(
            lambda: self.move_requested.emit(self._profile)
        )
        self.more_menu.addAction("Uninstall or remove…").triggered.connect(
            lambda: self.remove_requested.emit(self._profile)
        )
        # App menu / desktop / Steam (#1759, #2342): the label says what a click does now.
        self.more_menu.addSeparator()
        self.menu_shortcut_action = self.more_menu.addAction(i18n.tr("Add to app menu"))
        self.menu_shortcut_action.triggered.connect(lambda: self._emit_shortcut("menu"))
        self.desktop_shortcut_action = self.more_menu.addAction(i18n.tr("Add to desktop"))
        self.desktop_shortcut_action.triggered.connect(lambda: self._emit_shortcut("desktop"))
        self.steam_shortcut_action = self.more_menu.addAction(i18n.tr("Add to Steam"))
        self.steam_shortcut_action.setToolTip(i18n.tr("As a non-Steam game; Steam must be closed"))
        self.steam_shortcut_action.triggered.connect(lambda: self._emit_shortcut("steam"))
        self._shortcut_present = {"menu": False, "desktop": False, "steam": False}
        self.more_menu.aboutToShow.connect(self._refresh_shortcut_actions)
        self.more_button.setMenu(self.more_menu)
        header.addWidget(self.more_button)
        root.addLayout(header)

        # ---- a compromised result stays visible until the player dismisses it -----
        self.safety_banner = QFrame()
        self.safety_banner.setObjectName("Banner")
        banner_row = QHBoxLayout(self.safety_banner)
        banner_row.setContentsMargins(18, 8, 12, 8)
        banner_row.setSpacing(10)
        self.safety_banner_label = QLabel(
            i18n.tr(
                "Safety check: this game shows signs of being compromised. Read the result "
                "before you launch it."
            )
        )
        self.safety_banner_label.setWordWrap(True)
        banner_row.addWidget(self.safety_banner_label, 1)
        self.safety_dismiss = QPushButton(i18n.tr("Dismiss"))
        self.safety_dismiss.setObjectName("GhostButton")
        self.safety_dismiss.clicked.connect(self._dismiss_safety)
        banner_row.addWidget(self.safety_dismiss)
        self.safety_banner.setVisible(False)
        root.addWidget(self.safety_banner)

        # ---- hero ----------------------------------------------------------
        hero = HeroCard()
        self.hero = hero
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(26, 24, 26, 24)
        hero_layout.setSpacing(26)

        copy = QVBoxLayout()
        copy.setSpacing(9)
        self.kicker = QLabel("NOT PLAYED YET")
        self.kicker.setObjectName("HeroKicker")
        copy.addWidget(self.kicker)

        self.title = QLabel("")
        self.title.setObjectName("HeroTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        copy.addWidget(self.title)

        meta_row = FlowLayout(spacing=9)  # wraps in a narrow window, like the buttons below
        self.badge = QLabel("")
        self.badge.setObjectName("Pill")
        meta_row.addWidget(self.badge)
        self.sandbox_pill = QLabel("SANDBOX")
        self.sandbox_pill.setObjectName("Pill")
        set_state_property(self.sandbox_pill, "info")
        self.sandbox_pill.setToolTip(_SANDBOX_TIP)
        self.sandbox_pill.setVisible(False)
        meta_row.addWidget(self.sandbox_pill)
        self.backend_label = QLabel("")
        self.backend_label.setObjectName("Muted")
        meta_row.addWidget(self.backend_label)
        self.version_label = QLabel("")
        self.version_label.setObjectName("Dim")
        meta_row.addWidget(self.version_label)
        # The resource quality a game was installed with (WuWa SD/HD/UHD, #990).
        self.choice_label = QLabel("")
        self.choice_label.setObjectName("Dim")
        self.choice_label.setToolTip("Change it in Settings → Game options.")
        self.choice_label.setVisible(False)
        meta_row.addWidget(self.choice_label)
        self.account_label = QLabel("")
        self.account_label.setObjectName("Muted")
        self.account_label.setVisible(False)
        meta_row.addWidget(self.account_label)
        meta_row.addWidget(self._build_maintenance_pill())  # from the publisher's news (#2155)
        copy.addLayout(meta_row)

        # One line, elided, with the whole step in the tooltip (#1737): a wrapped
        # status used to draw two lines inside one line of pill height and clip both.
        self.detail_label = OneLineLabel("")
        self.detail_label.setObjectName("Hint")
        # A soft pill sized to its text: readable over white key art without reading as a
        # second, empty progress bar across the page.
        self.detail_label.setStyleSheet(
            "color: rgba(255, 255, 255, 235); background-color: rgba(10, 14, 22, 165); "
            "border: 1px solid rgba(255, 255, 255, 28); padding: 3px 10px; border-radius: 10px;"
        )
        copy.addWidget(self.detail_label, 0, Qt.AlignmentFlag.AlignLeft)

        # Informational note from the backend (e.g. "coming to Steam").
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("Hint")
        self.notice_label.setWordWrap(True)
        self.notice_label.setTextFormat(Qt.TextFormat.RichText)
        # Internal links fold the notice (#992); outside ones go through _open_external.
        self.notice_label.setOpenExternalLinks(False)
        self.notice_label.linkActivated.connect(self._on_notice_link)
        self.notice_label.setVisible(False)
        self._notice_kind = ""
        self._notice_open: bool | None = None  # None: whole before install, short after
        copy.addWidget(self.notice_label)
        # The scrims leave the top right of light key art bright; a soft shadow keeps the lines
        # under the title readable there (2026-11-20 user simulation).
        for label in (
            self.title,
            self.backend_label,
            self.version_label,
            self.choice_label,
            self.account_label,
            self.detail_label,
            self.notice_label,
        ):
            _text_shadow(label)
        hero.set_backed(
            [
                self.backend_label,
                self.version_label,
                self.choice_label,
                self.account_label,
                self.notice_label,
            ]
        )
        copy.addStretch(1)

        self.primary = QPushButton("LAUNCH")
        self.primary.setObjectName("Primary")
        self.primary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.primary.setMinimumHeight(52)
        self.primary.clicked.connect(self._on_primary)
        primary_row = QHBoxLayout()
        primary_row.setSpacing(8)
        primary_row.addWidget(self.primary, 1)
        # Like Steam: the big button says PLAYING and a small x ends the session.
        self.stop_button = QPushButton("\u2715")
        self.stop_button.setObjectName("StopButton")  # solid over the art (user sim r2v 015)
        self.stop_button.setAccessibleName("Stop game")
        self.stop_button.setToolTip("Stop game")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setMinimumHeight(52)
        self.stop_button.setMinimumWidth(52)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.stop_button.setVisible(False)
        primary_row.addWidget(self.stop_button)
        copy.addLayout(primary_row)

        # An icon, not a word: the pause symbol reads the same in every language.
        self.pause_button = QPushButton()
        self.pause_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPause))
        self.pause_button.setIconSize(QSize(22, 22))
        self.pause_button.setAccessibleName("Pause")
        self.pause_button.setObjectName("GhostButton")
        self.pause_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_button.setToolTip(
            "Stop for now. Everything downloaded so far is kept, and Resume carries on from there."
        )
        self.pause_button.clicked.connect(self.pause_requested.emit)
        self.pause_button.setVisible(False)
        copy.addWidget(self.pause_button)

        # A paused download has no CANCEL on the primary (it reads RESUME): give it its own way out.
        self.cancel_paused_button = QPushButton("Stop download")
        self.cancel_paused_button.setObjectName("GhostButton")
        self.cancel_paused_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_paused_button.setToolTip(
            "Stop this download instead of resuming it. What is already downloaded stays on disk."
        )
        self.cancel_paused_button.clicked.connect(self.cancel_requested.emit)
        self.cancel_paused_button.setVisible(False)
        copy.addWidget(self.cancel_paused_button)

        # Only while the install waits for a free slot: no dragging, just two plain choices.
        self.queue_row = QWidget()
        queue_layout = QHBoxLayout(self.queue_row)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.setSpacing(8)
        self.queue_next_btn = QPushButton("Download next")
        self.queue_next_btn.setObjectName("GhostButton")
        self.queue_next_btn.setToolTip("Move this game to the front of the waiting line.")
        self.queue_next_btn.clicked.connect(self.queue_next_requested.emit)
        self.queue_now_btn = QPushButton("Download now")
        self.queue_now_btn.setObjectName("GhostButton")
        self.queue_now_btn.setToolTip(
            "Pause the download that is running, start this one, and carry on with the other "
            "afterwards. Nothing already downloaded is lost."
        )
        self.queue_now_btn.clicked.connect(self.queue_now_requested.emit)
        queue_layout.addWidget(self.queue_next_btn)
        queue_layout.addWidget(self.queue_now_btn)
        queue_layout.addStretch(1)
        self.queue_row.setVisible(False)
        copy.addWidget(self.queue_row)

        # Wraps onto a second line in a narrow window: a single row (up to eight buttons) beside
        # the cover made the page wider than the smallest window, and the header's Settings and
        # More buttons (Remove, Move) fell off the right edge (b23-rc2 click-through).
        secondary = FlowLayout(spacing=8)
        self.login = QPushButton("Log in")
        self.login.setObjectName("GhostButton")
        self.login.clicked.connect(lambda: self.action_requested.emit("login"))
        self.login.setVisible(False)
        self.logout = QPushButton("Log out")
        self.logout.setObjectName("GhostButton")
        self.logout.clicked.connect(lambda: self.action_requested.emit("logout"))
        self.logout.setVisible(False)
        # While the primary says UPDATE this button plays the installed version instead, so
        # the page never shows two Update buttons and a failing update check never locks
        # the game (#1907). ``_refresh_actions`` sets its text and what it does.
        self.update_btn = QPushButton("Update")
        self.update_btn.setObjectName("GhostButton")
        self._update_btn_op = "update"
        self.update_btn.clicked.connect(lambda: self.action_requested.emit(self._update_btn_op))
        self.predownload_btn = QPushButton()
        self.predownload_btn.setObjectName("GhostButton")
        self.predownload_btn.clicked.connect(self._on_predownload_clicked)
        self.predownload_btn.setVisible(False)
        self.verify = QPushButton("Check game files")
        self.verify.setObjectName("GhostButton")
        self.verify.setToolTip(
            "Compares the installed game files with the official list. "
            "Does not change or download anything."
        )
        self._verify_tip = self.verify.toolTip()
        self.verify.clicked.connect(lambda: self.action_requested.emit("verify"))
        self.quick_check_btn = QPushButton(i18n.tr("Quick check"))
        self.quick_check_btn.setObjectName("GhostButton")
        self.quick_check_btn.setToolTip(
            i18n.tr(
                "Checks that every game file is there at its expected size, in seconds. "
                "Does not compare contents: use Check game files for that."
            )
        )
        self._quick_check_tip = self.quick_check_btn.toolTip()
        self.quick_check_btn.clicked.connect(lambda: self.action_requested.emit("verify_quick"))
        self.quick_check_btn.setVisible(False)
        self.repair_btn = QPushButton("Repair files")
        self.repair_btn.setObjectName("GhostButton")
        self.repair_btn.setToolTip(
            "Re-check every game file and re-download the ones that are missing or damaged"
        )
        self._repair_tip = self.repair_btn.toolTip()
        self.repair_btn.clicked.connect(lambda: self.action_requested.emit("repair"))
        self.steam_setup_btn = QPushButton("Set up")
        self.steam_setup_btn.setObjectName("GhostButton")
        self.steam_setup_btn.setToolTip(
            "Checks this Steam game and fixes what is missing: video support, a prefix "
            "component, an optional runner. Asks before changing anything."
        )
        self.steam_setup_btn.setVisible(False)
        self.steam_setup_btn.clicked.connect(self.steam_setup_requested.emit)
        self.safety = QPushButton(i18n.tr("Safety check"))
        self.safety.setObjectName("GhostButton")
        self.safety.setToolTip(
            i18n.tr(
                "Looks for signs of known attacks in this game's files. "
                "It only reads: nothing is changed or uploaded."
            )
        )
        self.safety.clicked.connect(lambda: self.safety_check_requested.emit(self._profile))
        self.logs = QPushButton("Open logs")
        self.logs.setObjectName("GhostButton")
        self.logs.clicked.connect(self._open_logs)
        self.report = QPushButton("Report a problem")
        self.report.setObjectName("GhostButton")
        self.report.clicked.connect(lambda: self.report_requested.emit(self._profile))
        for button in (
            self.login,
            self.logout,
            self.update_btn,
            self.predownload_btn,
            self.verify,
            self.quick_check_btn,
            self.repair_btn,
            self.steam_setup_btn,
            self.safety,
            self.logs,
            self.report,
        ):
            secondary.addWidget(button)
        copy.addLayout(secondary)

        self.safety_status = QLabel("")
        self.safety_status.setObjectName("Muted")
        self.safety_status.setWordWrap(True)
        self.safety_status.setVisible(False)
        copy.addWidget(self.safety_status)

        self.remember = QCheckBox(_REMEMBER_TEXT)
        self.remember.setToolTip(_REMEMBER_TIP)
        self.remember.setVisible(False)
        self.remember.clicked.connect(self._on_remember_clicked)
        copy.addWidget(self.remember)

        self.sandbox = QCheckBox("Sandbox: hide my home folder")
        self.sandbox.setToolTip(_SANDBOX_TIP)
        self.sandbox.setVisible(False)
        self.sandbox.clicked.connect(self._on_sandbox_clicked)
        self.switch_row = FlowLayout(spacing=12)
        self.switch_row.addWidget(self.sandbox)
        self.page_switches: dict[str, QCheckBox] = {}
        copy.addLayout(self.switch_row)

        # The Graphics API choice for the games marked for it (#2219): the Settings value.
        graphics_row = QHBoxLayout()
        graphics_row.setContentsMargins(0, 0, 0, 0)
        graphics_row.setSpacing(8)
        self.graphics_label = QLabel(i18n.tr("Graphics API"))
        self.graphics_label.setVisible(False)
        graphics_row.addWidget(self.graphics_label)
        self.graphics_combo = QComboBox()
        self.graphics_combo.setVisible(False)
        self.graphics_combo.currentIndexChanged.connect(self._on_graphics_index_changed)
        graphics_row.addWidget(self.graphics_combo)
        graphics_row.addStretch(1)
        copy.addLayout(graphics_row)

        # The English patch (#1866): ticked means the patched files are in the install.
        patch_row = QHBoxLayout()
        patch_row.setContentsMargins(0, 0, 0, 0)
        patch_row.setSpacing(8)
        self.patch_switch = QCheckBox("English patch (KiboTL, unofficial)")
        self.patch_switch.setToolTip(_PATCH_TIP)
        self.patch_switch.setVisible(False)
        self.patch_switch.clicked.connect(self._on_patch_clicked)
        patch_row.addWidget(self.patch_switch)
        self.patch_update_btn = QPushButton(i18n.tr("Update patch"))
        self.patch_update_btn.setObjectName("GhostButton")
        self.patch_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.patch_update_btn.setToolTip(_PATCH_UPDATE_TIP)
        self.patch_update_btn.setVisible(False)
        self.patch_update_btn.clicked.connect(self._on_patch_update_clicked)
        patch_row.addWidget(self.patch_update_btn)
        patch_row.addStretch(1)
        copy.addLayout(patch_row)
        # Why the patch is not active, e.g. the game updated itself to another build (#1894).
        self.patch_note = QLabel("")
        self.patch_note.setObjectName("Muted")
        self.patch_note.setWordWrap(True)
        self.patch_note.setVisible(False)
        copy.addWidget(self.patch_note)

        # The Language row (#2054): translations from third-party patchers, each run after its
        # own notice.
        external_row = QHBoxLayout()
        external_row.setContentsMargins(0, 0, 0, 0)
        external_row.setSpacing(8)
        self.language_label = QLabel(i18n.tr("Language"))
        self.language_label.setVisible(False)
        external_row.addWidget(self.language_label)
        self.language_combo = QComboBox()
        self.language_combo.setVisible(False)
        self.language_combo.currentIndexChanged.connect(self._on_language_picked)
        external_row.addWidget(self.language_combo)
        self.external_btn = QPushButton("")
        self.external_btn.setObjectName("GhostButton")
        self.external_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.external_btn.setVisible(False)
        self.external_btn.clicked.connect(self._on_external_clicked)
        external_row.addWidget(self.external_btn)
        external_row.addStretch(1)
        copy.addLayout(external_row)
        # Below the button and wrapped: the lines say what to do next and run long (rc3).
        self.external_status = QLabel("")
        self.external_status.setObjectName("Muted")
        self.external_status.setWordWrap(True)
        # It can carry a reason from the index (#2060): text only, never markup.
        self.external_status.setTextFormat(Qt.TextFormat.PlainText)
        self.external_status.setVisible(False)
        copy.addWidget(self.external_status)
        # The site's guide to the flow: the tools' guide_url, set by
        # _apply_external_row. Opened by _open_external (http(s) only), never by Qt itself.
        self.language_guide = QLabel("")
        self.language_guide.setObjectName("Muted")
        self.language_guide.setTextFormat(Qt.TextFormat.RichText)
        self.language_guide.setOpenExternalLinks(False)
        self.language_guide.setWordWrap(True)
        # Looked up at click time, like the notice's links, so a patched opener is honoured.
        self.language_guide.linkActivated.connect(lambda url: self._open_external(url))
        self.language_guide.setVisible(False)
        copy.addWidget(self.language_guide)

        hero_layout.addLayout(copy, 1)

        self.art = QFrame()
        self.art.setObjectName("ArtFrame")
        self.art.setFixedSize(212, 268)
        art_layout = QVBoxLayout(self.art)
        art_layout.setContentsMargins(6, 6, 6, 6)
        self.art_label = QLabel()
        self.art_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        art_layout.addWidget(self.art_label)
        hero_layout.addWidget(self.art, 0, Qt.AlignmentFlag.AlignTop)

        # The header keeps its own height: without news (or console) to fill the page it used to
        # take the spare room and push LAUNCH to the bottom. The spare room goes
        # to the spacer added last instead.
        hero.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root.addWidget(hero)

        # ---- operation banners (official media) ---------------------------
        self.banners = BannerStrip(self, loader=self.images)
        self.banners.clicked.connect(self._open_external)
        root.addWidget(self.banners)

        # ---- known issues (the project's notices for this game, #2093) ----
        root.addWidget(self._build_known_issues())

        # ---- news (publisher's own feed, when the backend has one) --------
        self.news_frame = QFrame()
        self.news_frame.setObjectName("NewsSection")
        news_layout = QVBoxLayout(self.news_frame)
        news_layout.setContentsMargins(16, 12, 16, 14)
        news_layout.setSpacing(6)
        news_head = QHBoxLayout()
        news_label = QLabel("NEWS")
        news_label.setObjectName("Section")
        news_head.addWidget(news_label)
        news_head.addStretch(1)
        self.news_hint = QLabel("News unavailable")
        self.news_hint.setObjectName("Muted")
        news_head.addWidget(self.news_hint, 0, Qt.AlignmentFlag.AlignRight)
        self.news_retry = QPushButton("Retry")
        self.news_retry.setObjectName("GhostButton")
        self.news_retry.setVisible(False)
        self.news_retry.clicked.connect(lambda: self.action_requested.emit("news"))
        news_head.addWidget(self.news_retry, 0, Qt.AlignmentFlag.AlignRight)
        news_layout.addLayout(news_head)
        self.news_reason = QLabel("")
        self.news_reason.setObjectName("Muted")
        self.news_reason.setWordWrap(True)
        self.news_reason.setVisible(False)
        news_layout.addWidget(self.news_reason)
        self.news_grid = QGridLayout()
        self.news_grid.setContentsMargins(0, 0, 0, 0)
        self.news_grid.setHorizontalSpacing(10)
        self.news_grid.setVerticalSpacing(10)
        news_layout.addLayout(self.news_grid)
        self.news_credit = QLabel(CREDIT)
        self.news_credit.setObjectName("Dim")
        self.news_credit.setWordWrap(True)
        news_layout.addWidget(self.news_credit)
        self.news_rows: list[NewsCard] = []
        self._news_key: tuple | None = None
        self._news_fallback: list[str] = []
        self._set_news_visible(False)
        root.addWidget(self.news_frame, 1)

        # ---- progress / step ----------------------------------------------
        progress_frame = QFrame()
        progress_frame.setObjectName("StatsBar")
        progress_layout = QVBoxLayout(progress_frame)
        progress_layout.setContentsMargins(16, 12, 16, 14)
        progress_layout.setSpacing(8)
        step_row = QHBoxLayout()
        self.step_label = _NotifyLabel("")
        self.step_label.setObjectName("Hint")
        self.step_label.text_changed.connect(self._sync_progress_frame)
        self.step_label.setWordWrap(True)
        step_row.addWidget(self.step_label, 1)
        self.skip_button = QPushButton("Skip this step")
        self.skip_button.setObjectName("GhostButton")
        self.skip_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_button.setToolTip(
            "Stops the installer and unpacks the component's files instead. The launch carries on."
        )
        self.skip_button.setHidden(True)
        self.skip_button.clicked.connect(self._on_skip_clicked)
        step_row.addWidget(self.skip_button, 0, Qt.AlignmentFlag.AlignRight)
        self.elapsed_label = QLabel("")
        self.elapsed_label.setObjectName("Muted")
        step_row.addWidget(self.elapsed_label, 0, Qt.AlignmentFlag.AlignRight)
        progress_layout.addLayout(step_row)
        self.progress = QProgressBar()
        self._eta = EtaEstimator()
        self._speed = SpeedMeter()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setVisible(False)
        progress_layout.addWidget(self.progress)
        self.progress_frame = progress_frame
        root.addWidget(progress_frame)
        self._sync_progress_frame()

        # ---- QR (STOVE login only) -----------------------------------------
        # The auth worker emits a step event whose data carries the QR png path;
        # it is shown as an in-app overlay card, centred over the page.
        self.qr_frame = _QrPanel(self)
        self.qr_label = self.qr_frame.label
        self.qr_hint = self.qr_frame.hint
        self.qr_frame.cancel_clicked.connect(self.cancel_requested.emit)
        self.qr_frame.remember_clicked.connect(self._on_remember_clicked)

        # ---- console --------------------------------------------------------
        self.output_head = QWidget()
        log_head = QHBoxLayout(self.output_head)
        log_head.setContentsMargins(0, 0, 0, 0)
        log_label = QLabel("OUTPUT")
        log_label.setObjectName("LogHeader")
        log_head.addWidget(log_label)
        log_head.addStretch(1)
        self.console_toggle = QPushButton("Show output")
        self.console_toggle.setObjectName("GhostButton")
        self.console_toggle.clicked.connect(self._toggle_console)
        log_head.addWidget(self.console_toggle)
        clear = QPushButton("Clear")
        clear.setObjectName("GhostButton")
        clear.clicked.connect(self._clear_console)
        log_head.addWidget(clear)
        root.addWidget(self.output_head)

        self.console = QPlainTextEdit()
        self.console.setObjectName("Console")
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(5000)
        self.console.setPlaceholderText("Nadare's progress messages will appear here…")
        root.addWidget(self.console, 1)
        # Takes the spare height only while nothing with a stretch (news, console) is shown.
        root.addStretch(0)

        self._set_console_expanded(self._console_preference)
        self._refresh_actions()

    def _set_page_notice(self, kind: str) -> None:
        self._notice_kind = kind
        self._render_notice()

    def _render_notice(self) -> None:
        """The backend's notice: whole before the game is installed, one line after (#992)."""
        notice = page_notice(self._notice_kind)
        if not notice:
            self.notice_label.clear()
            self.notice_label.setVisible(False)
            return
        text, url = notice[0], notice[1]
        label = notice[2] if len(notice) > 2 else "Learn more"
        summary = page_summary(self._notice_kind)
        foldable = bool(summary) and summary != text.strip()
        status = getattr(self, "_status", None)
        interrupted = status is not None and (status.data or {}).get("update_interrupted")
        installed = status is not None and (status.state != "not_installed" or interrupted)
        whole = not foldable or (
            self._notice_open if self._notice_open is not None else not installed
        )
        link = self._notice_link(url, label)
        if not foldable:
            body = f"{html.escape(text)} {link}"
        elif whole:
            body = f"{html.escape(text)} {self._notice_link('nadare:less', 'Show less')} · {link}"
        else:
            more = self._notice_link(
                "nadare:more", i18n.tr("Show more") if interrupted else "How this game runs"
            )
            body = f"{html.escape(summary)} {more} · {link}"
        self.notice_label.setText(body)
        self.notice_label.setVisible(True)

    @staticmethod
    def _notice_link(href: str, text: str) -> str:
        """A notice link in a blue that reads on the hero's dark backing (#2427)."""
        return (
            f'<a href="{html.escape(href, quote=True)}" style="color:{HERO_LINK}">'
            f"{html.escape(text)}</a>"
        )

    def _on_notice_link(self, href: str) -> None:
        if href in ("nadare:more", "nadare:less"):
            self._notice_open = href == "nadare:more"
            self.notice_preference_changed.emit(self._notice_open)
            self._render_notice()
            return
        self._open_external(href)

    def set_notice_preference(self, expanded: bool | None) -> None:
        """The saved "How this game runs" choice; ``None`` lets the install state decide."""
        self._notice_open = expanded
        self._render_notice()

    # ---- profile -----------------------------------------------------------
    def set_safety_result(self, result: safetycheck.SafetyResult | None) -> None:
        """Show the latest result; a compromise keeps its banner until dismissed.

        A no-list answer is not a finding: nothing was checked, so nothing stays on the page.
        """
        if result is None or result.level == safetycheck.NO_LIST:
            self.safety_status.setText("")
            self.safety_status.setVisible(False)
            self.safety_banner.setVisible(False)
            return
        if result.level == safetycheck.CANCELLED or result.cancelled:
            return  # nothing was learned: the previous answer stays on screen
        self.safety_status.setText(safetycheck.result_summary(result))
        self.safety_status.setVisible(True)
        keep_warning = (
            result.truncated
            or result.level in (safetycheck.INCOMPLETE, safetycheck.ERROR)
        ) and not self.safety_banner.isHidden()
        self.safety_banner.setVisible(
            not result.dismissed and (
                result.level == safetycheck.COMPROMISED or result.compromise_warning or keep_warning
            )
        )

    def set_safety_running(self, running: bool) -> None:
        """One manual run at a time; the button says what is happening."""
        self.safety.setEnabled(not running)
        self.safety.setText(i18n.tr("Checking…") if running else i18n.tr("Safety check"))

    def _dismiss_safety(self) -> None:
        self.safety_banner.setVisible(False)
        self.safety_dismissed.emit(self._profile)

    #: ``profile -> (in the app menu, in Steam)``; MainWindow sets the real one (#1759).
    shortcut_state = staticmethod(lambda profile: (False, False))
    #: ``profile -> on the desktop``; MainWindow sets the real one (#2342).
    desktop_state = staticmethod(lambda profile: False)

    def _refresh_shortcut_actions(self) -> None:
        in_menu, in_steam = self.shortcut_state(self._profile) if self._profile else (False, False)
        on_desktop = bool(self._profile) and self.desktop_state(self._profile)
        self._shortcut_present = {"menu": in_menu, "desktop": on_desktop, "steam": in_steam}
        remove_menu, add_menu = i18n.tr("Remove from app menu"), i18n.tr("Add to app menu")
        remove_desk, add_desk = i18n.tr("Remove from desktop"), i18n.tr("Add to desktop")
        remove_steam, add_steam = i18n.tr("Remove from Steam"), i18n.tr("Add to Steam")
        self.menu_shortcut_action.setText(remove_menu if in_menu else add_menu)
        self.desktop_shortcut_action.setText(remove_desk if on_desktop else add_desk)
        self.steam_shortcut_action.setText(remove_steam if in_steam else add_steam)
        for action in (
            self.menu_shortcut_action,
            self.desktop_shortcut_action,
            self.steam_shortcut_action,
        ):
            action.setEnabled(bool(self._profile))

    def _emit_shortcut(self, where: str) -> None:
        if not self._profile:
            return
        verb = "remove" if self._shortcut_present.get(where) else "add"
        self.shortcut_requested.emit(self._profile, f"{where}-{verb}")

    def set_profile(
        self,
        name: str,
        profile: dict[str, Any],
        snapshot: GameSnapshot | None = None,
    ) -> None:
        """Point the page at ``name``, replaying ``snapshot`` without a flash.

        The snapshot (last status/news/media) is applied before the first
        ``_refresh_actions`` so a game switch never shows an "unknown" pill or
        a CHECKING/CANCEL primary button while the background refresh runs.
        """
        self._profile = name
        self._profile_data = dict(profile)
        self._profile_seq += 1
        self._media_seq += 1
        self._status = None
        self._found_copy = None  # an offer for one game never follows to the next
        self._unfinished_removal = []
        self._busy_elsewhere = False
        self._patch_applied = False
        self._patch_outdated = False
        self._patch_note = ""  # a build note hides the switch; it never follows to the next game
        self._patch_paused = ""  # a paused overlay (#2054) never follows to the next game either
        self._external_tools = ()
        self._external_state = "none"
        self._external_active = ""
        self._external_off = {}
        self._language_choice = ""
        self._language_holdings = None
        # Until this game's status lands, the previous game's predownload button must not show.
        self._predownload_version = ""
        self._predownload_ready = False
        self._predownload_running = False
        self._predownload_fraction = None
        self.predownload_btn.setVisible(False)
        # Switching games ends the previous game's operation on this page. The
        # timer/elapsed clock belonged to that page state; MainWindow restores
        # set_busy below when the *new* profile is itself running an operation.
        self._timer.stop()
        self._started_at = 0.0
        self._last_step_at = 0.0
        self._busy_op = None
        self._operation_detail = ""
        self._sandbox_active = None
        self._paused_op = None
        self._failed_op = None
        self._awaiting_status = False
        self._primary_grace_until = 0.0
        title = profile_title(name, profile)
        self.title.setText(title)
        self.kicker.setText("NOT PLAYED YET")
        self.kicker.setVisible(False)
        kind = str(profile.get("backend") or "")
        self.backend_label.setText(backend_label(kind))
        # "Steam game" and "Wine / Proton game" say what the page already shows.
        self.backend_label.setVisible(kind.strip().lower() not in _SELF_EVIDENT_BACKENDS)
        self._set_page_notice(str(profile.get("backend") or ""))
        self._render_known_issues()
        self.version_label.setText("")
        self.version_label.setToolTip("")
        choice = install_choice_label(kind, profile)
        self.choice_label.setText(choice)
        self.choice_label.setVisible(bool(choice))
        self.hero.set_source(None)
        self.art.setVisible(True)  # until this game's hero art lands, the poster is the art
        self.banners.set_banners([])
        self.safety_status.setText("")
        self.safety_status.setVisible(False)
        self.safety_banner.setVisible(False)
        self.set_safety_running(False)
        self.console.clear()
        self._last_line = ""
        self.step_label.setText("")
        self.elapsed_label.setText("")
        self.progress.setVisible(False)
        self.progress.setValue(0)
        self._set_badge("checking", "")
        self._set_detail("")
        # Until this game's status lands, the previous game's "Logged in as …" must not show.
        self.account_label.setText("")
        self.account_label.setVisible(False)
        self._hide_qr()
        self._clear_news()
        self._set_console_expanded(self._console_preference)

        self._news_fallback = list(profile_art_candidates(profile))
        self._load_profile_art(self._news_fallback, title)
        if snapshot is not None:
            if snapshot.status is not None:
                self._apply_status(snapshot.status)
            if snapshot.news is not None:
                self.set_news(snapshot.news)
            if snapshot.media is not None:
                self.set_media(snapshot.media.get("hero"), snapshot.media.get("banners") or [])
            if snapshot.qr:
                self._show_qr(snapshot.qr)
        self._refresh_actions()

    def _load_profile_art(self, candidates: list[str], title: str) -> None:
        """Decode the profile cover off the GUI thread; placeholder until ready."""
        seq = self._profile_seq
        self.art_label.setPixmap(cover_pixmap(None, 200, 256, title, radius=9))

        def apply(pixmap: QPixmap | None) -> None:
            if seq != self._profile_seq:
                return  # the user already switched away
            try:
                self.art_label.setPixmap(cover_pixmap(pixmap, 200, 256, title, radius=9))
            except RuntimeError:
                return  # the widget was destroyed while the decode was pending

        self.images.request(candidates, 200, 256, apply, crop=True, cover=True)

    @property
    def profile(self) -> str:
        return self._profile

    def set_media(self, hero_path: str | None, banners: list[dict] | None = None) -> None:
        """Apply official media: a full-bleed hero background and banners.

        Called after the background media worker finishes; an empty result
        leaves today's plain hero card in place. The hero is decoded off the
        GUI thread and only applied if the page still shows this profile.
        """
        self._media_seq += 1
        seq = self._media_seq
        if hero_path:

            def apply(pixmap: QPixmap | None) -> None:
                if seq != self._media_seq:
                    return
                try:
                    if pixmap is None or pixmap.isNull():
                        self.hero.set_source(None)
                        self.art.setVisible(True)
                        return
                    self.hero.set_source(pixmap)
                    self.art.setVisible(False)
                except RuntimeError:
                    return  # the widget was destroyed while the decode was pending

            self.images.request([str(hero_path)], 1600, 640, apply, crop=True)
        else:
            self.hero.set_source(None)
            self.art.setVisible(True)
        self.banners.set_banners(list(banners or []))

    def wait_for_images(self, timeout_ms: int = 5000) -> None:
        """Block until scheduled image decodes have delivered their callbacks."""
        self.images.wait(timeout_ms)

    def set_predownload_progress(
        self, active: bool, fraction: float | None = None
    ) -> None:
        """Show a predownload running beside the normal page, without disabling Play."""
        self._predownload_running = active
        self._predownload_fraction = fraction if active else None
        self._refresh_predownload_button()

    def _on_predownload_clicked(self) -> None:
        if self._predownload_running:
            self.predownload_cancel_requested.emit()
        else:
            self.predownload_requested.emit()

    def _refresh_predownload_button(self) -> None:
        """Pick the one of four states the button can have, or hide it when there is none."""
        version = self._predownload_version
        if self._predownload_running:
            text = f"Predownloading {version}…" if version else "Predownloading…"
            if self._predownload_fraction is not None:
                percent = int(self._predownload_fraction * 100)
                text = f"{text} {percent}%"
            self.predownload_btn.setText(text)
            self.predownload_btn.setToolTip(
                "Click to stop. What is downloaded so far is kept."
            )
            self.predownload_btn.setEnabled(True)
            self.predownload_btn.setVisible(True)
        elif not version:
            self.predownload_btn.setVisible(False)
        elif self._predownload_ready:
            self.predownload_btn.setText(f"{version} predownloaded")
            self.predownload_btn.setToolTip(
                f"Version {version} is downloaded. The update on release day will use it."
            )
            self.predownload_btn.setEnabled(False)
            self.predownload_btn.setVisible(True)
        else:
            paused = self._paused_op is not None
            busy = self._busy_op not in (None, "launch", "stop")
            self.predownload_btn.setText(f"Predownload {version}")
            if paused:
                self.predownload_btn.setToolTip(
                    i18n.tr("Resume or cancel the paused download first.")
                )
            elif busy:
                self.predownload_btn.setToolTip(
                    i18n.tr("Wait for the current operation to finish before predownloading.")
                )
            else:
                self.predownload_btn.setToolTip(
                    f"Download version {version} now, before it is released. "
                    "The game stays playable; on release day the update uses these files."
                )
            self.predownload_btn.setEnabled(not paused and not busy)
            self.predownload_btn.setVisible(True)

    @staticmethod
    def _polish(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    # ---- news ---------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if getattr(self, "qr_frame", None) is not None and not self.qr_frame.isHidden():
            self.qr_frame.reposition()
        if getattr(self, "news_grid", None) is None:
            return
        columns = self._news_columns()
        if columns != self.news_columns:
            self.news_columns = columns
            self._relayout_news()

    def _open_external(self, url: str) -> None:
        open_external(url)

    def _forget_last_line(self, *_args: object) -> None:
        self._last_line = ""

__all__ = [
    "BannerStrip",
    "ElidedLabel",
    "GameSnapshot",
    "GameView",
    "HeroCard",
    "KnownIssueRow",
    "NewsCard",
    "NewsRow",
    "PRIMARY_LABELS",
    "OPERATION_TITLES",
    "operation_title",
    "_BUSY_STATES",
    "_CANCEL_GRACE_S",
    "_LAUNCH_EXIT_GRACE_S",
    "_PAUSED_TEXT",
    "_STATE_CHANGING",
    "_ANNOUNCED_ON_SUCCESS",
    "_GAME_END_LINES",
    "_RETRYABLE",
    "can_pause_kind",
    "_LOG_COLORS",
    "PRIMARY_LABELS",
    "_version_text",
    "_NEWS_THUMB_MAX_H",
    "_QR_SCAN_HINT",
    "_make_keyboard_link",
    "_format_news_date",
    "ElidedLabel",
    "OneLineLabel",
    "_ThumbnailLabel",
    "NewsCard",
    "_REMEMBER_TEXT",
    "_REMEMBER_TIP",
    "_SANDBOX_TIP",
    "_QrPanel",
]
