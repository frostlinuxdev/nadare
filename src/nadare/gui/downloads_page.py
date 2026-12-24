# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Downloads page: every running, waiting and paused install in one list (#773).

Presentation only. The main window works out the rows from the controller and says what each
button means; this page lays them out and reports which button was pressed for which game.
"""

from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .controls import tinted_pixmap
from .game_view_parts.shared import OneLineLabel
from .i18n import tr, tr_n
from .icon_tiles import fit_wide, letter_tile
from .images import ImageLoader
from .theme import (
    ACCENT,
    badge_style,
    rounded_pixmap,
    scaled,
    set_state_property,
)

#: A game's row: its picture, then the text. Every game row is this high in every state, so
#: a press on Update never moves the rows under the pointer.
ROW_HEIGHT = 132
ICON_SIZE, ICON_SIZE_NARROW, ICON_RADIUS = 84, 64, 18
#: Below this page width the icon gives its room to the text and the buttons.
NARROW = 940
#: A line of text and its buttons must stay one glance apart, also on a wide screen.
MAX_WIDTH = 1240

#: The operation a running row names in its one badge; any other state names itself (#b29).
_BADGE_OPERATIONS = {
    "install": "installing",
    "update": "updating",
    "repair": "repairing",
    "runner": "runner",
}

#: The operation a waiting or paused row names in its line, under the WAITING/PAUSED badge.
_OPERATION_WORDS = {
    "install": "Install",
    "update": "Update",
    "repair": "Repair",
    "runner": "Runner",
}


def _operation_word(operation: str) -> str:
    return _OPERATION_WORDS.get(operation, operation.capitalize())


def row_badge(state: str, operation: str) -> tuple[str, str]:
    """``(pill state, label)`` for a row's single badge.

    A running row says what it runs; a waiting, paused, finished or elsewhere row says that
    instead, so a queued install never claims to be installing while it waits.
    """
    if operation == "predownload":
        if state == "offered":
            return "info", tr("AVAILABLE EARLY")
        if state == "finished":
            return "ok", tr("READY")
        if state == "running":
            return "info", tr("PREDOWNLOADING")
    if state == "available":
        return "info", tr("UPDATE AVAILABLE")
    if state == "interrupted":
        if operation == "update":
            return "warn", tr("UPDATE INTERRUPTED")
        return "warn", tr("INSTALL INTERRUPTED")
    key = _BADGE_OPERATIONS.get(operation, operation) if state == "running" else state
    return badge_style(key)


#: A game whose operation lock another Nadare window or command holds (C5, r3b05 F2).
_ELSEWHERE_TEXT = (
    "Another Nadare window or command is installing, updating or removing this game. "
    "This row goes away when it is done."
)


def downloads_label(
    active: int, paused: int, available: int = 0, failed: int = 0
) -> tuple[str, str]:
    """``(text, tooltip)`` for the Downloads entry: running and waiting, and paused apart (#941)."""
    if failed:
        _, tip = downloads_label(active, paused, available)
        count = active + paused + available + failed
        return f"Downloads ({count})", " · ".join(filter(None, (tip, f"{failed} failed")))
    if available:
        count = active + paused + available
        _, tip = downloads_label(active, paused)
        updates = tr("Updates available: {count}", count=available)
        return f"Downloads ({count})", " · ".join(filter(None, (tip, updates)))
    if active and paused:
        return f"Downloads ({active} · {paused} paused)", (
            f"{active} downloading or waiting, {paused} paused"
        )
    if active:
        return f"Downloads ({active})", f"{active} downloading or waiting"
    if paused:
        return f"Downloads ({paused} paused)", f"{paused} paused"
    return "Downloads", ""


@dataclass
class DownloadRow:
    profile: str
    title: str
    operation: str  # install, update or repair
    state: str  # running, waiting, paused, elsewhere, available or interrupted
    detail: str = ""  # running: the current step, in the app's own words
    fraction: float | None = None  # running: 0..1, or None while nothing is measurable
    eta: str = ""
    ahead: int = 0  # waiting: how many waiting installs come first
    can_pause: bool = False  # running or waiting: the download resumes from what is on disk
    can_now: bool = False  # waiting: the running install can be paused to start this one
    parent_profile: str = ""  # runner rows: the game it belongs under, if any
    cancel_tip: str = ""  # a row that needs its own words for what Cancel stops
    blocked: str = ""  # reason an available update must wait
    art: tuple[str, ...] = ()  # icon files, best first, as the rail tries them (#1623)
    game: str = ""  # the game's own name, when the title says more than that


_CANCEL_TIP = "Stop this download and take it off this list."
#: A download that resumes from disk keeps its files when it is cancelled (#991).
_CANCEL_KEEPS_TIP = (
    "Stop this download and take it off this list. What is already downloaded stays on disk, "
    "and the game page offers Resume."
)


def _button(text: str, tip: str, *, main: bool = False) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("RowPrimary" if main else "GhostButton")
    button.setToolTip(tip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class _EmptyMark(QWidget):
    """The Downloads sign in a soft ring, for a page with nothing on it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(scaled(88), scaled(88))

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill, edge = QColor(ACCENT), QColor(ACCENT)
        fill.setAlpha(28)
        edge.setAlpha(70)
        painter.setBrush(fill)
        painter.setPen(QPen(edge, 1))
        painter.drawEllipse(QRectF(self.rect()).adjusted(1, 1, -1, -1))
        size = scaled(34)
        sign = tinted_pixmap("download", size, ACCENT)
        at = (self.width() - size) // 2
        painter.drawPixmap(at, at, size, size, sign)
        painter.end()


class DownloadRowWidget(QFrame):
    """One game's line: what it is doing and the buttons that make sense for its state."""

    clicked = pyqtSignal()

    def __init__(self, profile: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.profile = profile
        self._narrow = self._runner = False
        self.setObjectName("DownloadRow")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # Enter or Space opens the game page
        outer = QHBoxLayout(self)
        outer.setContentsMargins(16, 16, 20, 16)
        outer.setSpacing(scaled(18))

        # The game's icon, so a row is found at a glance (#1623): two letters until it is decoded.
        self.thumb = QLabel()
        self.thumb.setFixedSize(scaled(ICON_SIZE), scaled(ICON_SIZE))
        self.thumb.setAccessibleName("Game icon")
        self.art: tuple[str, ...] | None = None  # what the thumb was last asked to show
        self._seed = profile
        self._picture: QPixmap | None = None
        self.set_art(None)
        outer.addWidget(self.thumb)

        left = QVBoxLayout()
        left.setSpacing(scaled(6))
        left.addStretch(1)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.title_label = OneLineLabel()
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setObjectName("RowTitle")
        # A long custom title is elided with the full text in the tooltip, never the reason
        # the row grows past the window and pushes its buttons out of sight (#855, #b29).
        # Stretch 0 keeps a short title's width, so the badge sits right beside it; the
        # trailing stretch takes the rest and a long title still elides.
        head.addWidget(self.title_label)
        # The one state badge: what the row does while it runs, what it waits on otherwise.
        self.badge = QLabel()
        self.badge.setObjectName("Pill")
        self.badge.setTextFormat(Qt.TextFormat.PlainText)
        head.addWidget(self.badge)
        head.addStretch(1)
        left.addLayout(head)
        self.status_label = OneLineLabel()
        self.status_label.setObjectName("Muted")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        # One line, elided: a long file name must not make the row taller (the list would
        # jump under the pointer). The whole text stays in the tooltip.
        left.addWidget(self.status_label)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setObjectName("RowBar")
        left.addWidget(self.bar)
        # The transfer text gets its own line: its changing width must not resize the bar
        # from tick to tick (it jiggled). It elides like the others.
        self.eta_label = OneLineLabel()
        self.eta_label.setObjectName("Muted")
        self.eta_label.setTextFormat(Qt.TextFormat.PlainText)
        left.addWidget(self.eta_label)
        left.addStretch(1)
        outer.addLayout(left, 1)

        # The one number people look for, large enough to read from across the room.
        self.percent = QLabel()
        self.percent.setObjectName("RowPercent")
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.percent.setFixedWidth(scaled(88))
        self.percent.hide()
        outer.addWidget(self.percent)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.pause_btn = _button(
            "Pause", "Stop for now. Everything downloaded so far is kept, and Resume carries on."
        )
        self.resume_btn = _button("Resume", "Carry on from what is already downloaded.", main=True)
        self.next_btn = _button("Download next", "Move this game to the front of the line.")
        self.now_btn = _button(
            "Download now",
            "Pause the download that is running, start this one, and carry on with the other "
            "afterwards. Nothing already downloaded is lost.",
        )
        self.cancel_btn = _button("Cancel", _CANCEL_TIP)
        self.update_btn = _button(tr("Update"), tr("Update this game"), main=True)
        for button in (
            self.update_btn,
            self.pause_btn,
            self.resume_btn,
            self.next_btn,
            self.now_btn,
            self.cancel_btn,
        ):
            buttons.addWidget(button)
        outer.addLayout(buttons)

    def set_art(self, pixmap: QPixmap | None) -> None:
        """Show the icon, or the game's two letters when it is ``None``."""
        self._picture = pixmap
        size = self.thumb.width()
        radius = round(size * ICON_RADIUS / ICON_SIZE)
        if pixmap is None or pixmap.isNull():
            self.thumb.setPixmap(letter_tile(self._seed, size, radius))
        else:
            self.thumb.setPixmap(rounded_pixmap(fit_wide(pixmap, size), size, size, radius))

    def set_narrow(self, narrow: bool) -> None:
        # Four buttons and the game's name do not fit side by side in a small window.
        self.next_btn.setText("Next" if narrow else "Download next")
        self.now_btn.setText("Now" if narrow else "Download now")
        # The name needs the room more than the state, which the line below it tells too.
        self._narrow = narrow
        self._show_badge()
        size = scaled(ICON_SIZE_NARROW if narrow else ICON_SIZE)
        if size != self.thumb.width():
            self.thumb.setFixedSize(size, size)
            self.set_art(self._picture)

    def _show_badge(self) -> None:
        self.badge.setVisible(not self._narrow or self._runner)

    def apply(self, row: DownloadRow) -> None:
        runner = self._runner = row.operation == "runner"
        self._show_badge()
        # A runner has no picture. One that a game needs is indented under that game's row.
        left = scaled(44) if row.parent_profile else 18
        self.layout().setContentsMargins(*((left, 14, 20, 14) if runner else (16, 16, 20, 16)))
        self.setMinimumHeight(0 if runner else scaled(ROW_HEIGHT))
        self.setMaximumHeight(16777215 if runner else scaled(ROW_HEIGHT))
        self.thumb.setVisible(not runner)
        set_state_property(self.title_label, "runner" if runner else "")
        seed = row.game or row.title or row.profile
        if seed != self._seed:
            self._seed = seed
            self.set_art(self._picture)
        self.title_label.setText(row.title)  # OneLineLabel owns its elided-only tooltip
        self.setAccessibleName(
            f"{row.title}: runner download" if runner else f"{row.title}: open the game page"
        )
        pill_state, badge_text = row_badge(row.state, row.operation)
        self.badge.setText(badge_text)
        if self.badge.property("state") != pill_state:
            set_state_property(self.badge, pill_state)
        running = row.state == "running"
        waiting = row.state == "waiting"
        paused_offline = row.state == "paused_offline"
        paused = row.state in ("paused", "paused_offline")
        elsewhere = row.state == "elsewhere"
        available = row.state in ("available", "offered", "failed", "interrupted")
        if row.operation == "predownload":
            self.update_btn.setText(tr("Retry") if row.state == "failed" else tr("Download"))
            self.update_btn.setToolTip(tr("Download before release"))
        elif row.state == "interrupted":
            self.update_btn.setText(tr("Resume"))
            self.update_btn.setToolTip(tr("Finish the download that stopped part-way"))
        else:
            self.update_btn.setText(tr("Update"))
            self.update_btn.setToolTip(tr("Update this game"))
        self.update_btn.setVisible(available and not row.blocked)
        if available:
            self._set_status(" · ".join(filter(None, (row.blocked, row.detail))))
        elif elsewhere:
            self._set_status(_ELSEWHERE_TEXT)
        elif row.state == "finished":
            self._set_status(row.detail or "Finished")
        elif running:
            self._set_status(row.detail or "Starting…")
        elif waiting:
            word = _operation_word(row.operation)
            if row.ahead <= 0:
                self._set_status(f"{word} · Next in line")
            else:
                self._set_status(f"{word} · {tr_n('{n} installs ahead', row.ahead)}")
        elif paused_offline:
            self._set_status(
                f"{_operation_word(row.operation)} · "
                "Paused: offline. Resumes automatically when the connection returns."
            )
        else:
            self._set_status(
                f"{_operation_word(row.operation)} · Paused. Everything downloaded so far is kept."
            )
        self.bar.setVisible(running)
        self.eta_label.setVisible(running)
        self.percent.setVisible(running and not runner)
        if running:
            self.set_progress(row.fraction, row.detail, row.eta)
        self.pause_btn.setVisible((running or waiting) and row.can_pause)
        self.resume_btn.setVisible(paused)
        self.next_btn.setVisible(waiting and row.ahead > 0)
        self.now_btn.setVisible(waiting and row.can_now)
        # Nothing here can stop or resume another process's job; the lock would refuse it.
        self.cancel_btn.setVisible(not available and row.state not in ("finished", "elsewhere"))
        self.cancel_btn.setToolTip(
            row.cancel_tip or (_CANCEL_KEEPS_TIP if (row.can_pause or paused) else _CANCEL_TIP)
        )

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)  # OneLineLabel owns its elided-only tooltip

    def set_progress(self, fraction: float | None, detail: str, eta: str) -> None:
        if fraction is None:
            self.bar.setRange(0, 0)  # busy: nothing measurable yet
            self.percent.setText("")
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(max(0, min(100, int(round(fraction * 100)))))
            self.percent.setText(f"{self.bar.value()}%")
        self.eta_label.setText(eta)
        if detail:
            self._set_status(detail)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:  # noqa: N802 - Qt naming
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802 - Qt naming
        if event is not None and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Space,
        ):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class DownloadsPage(QWidget):
    predownload_requested = pyqtSignal(str, str)
    update_requested = pyqtSignal(str)
    pause_requested = pyqtSignal(str)
    resume_requested = pyqtSignal(str)
    cancel_requested = pyqtSignal(str)
    next_requested = pyqtSignal(str)
    now_requested = pyqtSignal(str)
    open_requested = pyqtSignal(str)
    store_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: dict[str, DownloadRowWidget] = {}
        self._last_rows: dict[str, DownloadRow] = {}
        self._images = ImageLoader(capacity=32, parent=self)
        root = QVBoxLayout(self)
        root.setContentsMargins(scaled(32), scaled(22), scaled(32), 0)
        root.setSpacing(scaled(18))
        self.title = QLabel(tr("Downloads"))
        self.title.setObjectName("PageTitle")
        heading = QHBoxLayout()
        heading.addWidget(self.title, 1)
        self.update_all_btn = _button(
            tr("Update all"), tr("Queue all available updates"), main=True
        )
        policy = self.update_all_btn.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.update_all_btn.setSizePolicy(policy)
        self.update_all_btn.hide()
        heading.addWidget(self.update_all_btn)
        self._head = QWidget()
        self._head.setLayout(heading)
        heading.setContentsMargins(0, 0, 0, 0)
        self._head.setMaximumWidth(scaled(MAX_WIDTH))
        root.addWidget(self._head)

        self.empty = QWidget()
        nothing = QVBoxLayout(self.empty)
        nothing.setSpacing(scaled(10))
        nothing.addStretch(4)
        nothing.addWidget(_EmptyMark(), 0, Qt.AlignmentFlag.AlignHCenter)
        nothing.addSpacing(scaled(10))
        self.empty_title = QLabel(tr("Nothing downloading"))
        self.empty_title.setObjectName("EmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        nothing.addWidget(self.empty_title)
        self.empty_label = QLabel(tr("Installs, updates and repairs show up here while they run."))
        self.empty_label.setObjectName("EmptyText")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        nothing.addWidget(self.empty_label)
        nothing.addSpacing(scaled(10))
        self.store_btn = _button(tr("Open the Store"), tr("Find a game to install"), main=True)
        self.store_btn.clicked.connect(lambda: self.store_requested.emit())
        nothing.addWidget(self.store_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        nothing.addStretch(5)
        root.addWidget(self.empty, 1)

        self._scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setMaximumWidth(scaled(MAX_WIDTH))
        self._list = QVBoxLayout(content)
        self._list.setContentsMargins(0, 0, 0, scaled(24))
        self._list.setSpacing(scaled(12))
        self._list.addStretch(1)
        scroll.setWidget(content)
        scroll.hide()
        root.addWidget(scroll, 1)

    def resizeEvent(self, event: QResizeEvent | None) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        for widget in self._rows.values():
            widget.set_narrow(self._narrow())

    def _narrow(self) -> bool:
        return self.width() < scaled(NARROW)

    def row_profiles(self) -> list[str]:
        return [self._list.itemAt(i).widget().profile for i in range(self._list.count() - 1)]

    def row(self, profile: str) -> DownloadRowWidget | None:
        return self._rows.get(profile)

    def set_rows(self, rows: list[DownloadRow]) -> None:
        current = {row.profile: row for row in rows}
        if current and current == self._last_rows and list(current) == list(self._last_rows):
            return
        self.update_all_btn.setVisible(
            sum(
                row.operation == "update"
                and row.state in ("available", "interrupted")
                and not row.blocked
                for row in rows
            )
            > 1
        )
        wanted = set(current)
        for profile in [name for name in self._rows if name not in wanted]:
            widget = self._rows.pop(profile)
            self._list.removeWidget(widget)
            widget.hide()
            widget.deleteLater()
        for index, row in enumerate(rows):
            widget = self._rows.get(row.profile)
            if widget is None:
                widget = DownloadRowWidget(row.profile)
                widget.set_narrow(self._narrow())
                self._wire(widget, row.profile)
                self._rows[row.profile] = widget
            if self._last_rows.get(row.profile) != row:
                widget.apply(row)
                self._request_art(widget, row.art)
            if self._list.itemAt(index).widget() is not widget:
                self._list.insertWidget(index, widget)
                widget.show()
        self._last_rows = current
        self.empty.setVisible(not rows)
        self._scroll.setVisible(bool(rows))

    def _request_art(self, widget: DownloadRowWidget, art: tuple[str, ...]) -> None:
        """Decode the row's icon in the background, once per change of its candidates."""
        if widget.art == art:
            return  # progress ticks re-apply rows; the icon has not changed
        widget.art = art
        if not art:
            widget.set_art(None)
            return
        size = scaled(ICON_SIZE)  # a narrower window scales it down

        def apply(pixmap: QPixmap | None) -> None:
            if self._rows.get(widget.profile) is widget and widget.art == art:
                widget.set_art(pixmap)

        self._images.request(art, size, size, apply, crop=False)

    def wait_for_art(self, timeout_ms: int = 5000) -> None:
        """Wait for pending cover decodes (tests)."""
        self._images.wait(timeout_ms)

    def _wire(self, widget: DownloadRowWidget, profile: str) -> None:
        if profile.startswith("predownload:"):
            name = profile.removeprefix("predownload:")
            widget.clicked.connect(lambda: self.open_requested.emit(name))
            for button, action in (
                (widget.update_btn, "start"),
                (widget.pause_btn, "pause"),
                (widget.resume_btn, "resume"),
                (widget.cancel_btn, "cancel"),
            ):
                button.clicked.connect(
                    lambda _checked=False, op=action: self.predownload_requested.emit(name, op)
                )
            return
        if not profile.startswith("runner:"):
            widget.clicked.connect(lambda: self.open_requested.emit(profile))
        for button, signal in (
            (widget.update_btn, self.update_requested),
            (widget.pause_btn, self.pause_requested),
            (widget.resume_btn, self.resume_requested),
            (widget.cancel_btn, self.cancel_requested),
            (widget.next_btn, self.next_requested),
            (widget.now_btn, self.now_requested),
        ):
            button.clicked.connect(lambda _checked=False, s=signal: s.emit(profile))

    def update_progress(self, profile: str, fraction: float | None, detail: str, eta: str) -> None:
        widget = self._rows.get(profile)
        if widget is not None:
            widget.set_progress(fraction, detail, eta)
