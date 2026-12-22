# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The Downloads page: every running, waiting and paused install in one list (#773).

Presentation only. The main window works out the rows from the controller and says what each
button means; this page lays them out and reports which button was pressed for which game.
"""

from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeyEvent, QMouseEvent, QPixmap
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

from .game_view_parts.shared import OneLineLabel
from .i18n import tr, tr_n
from .images import ImageLoader
from .theme import badge_style, cover_pixmap, scaled, set_state_property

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
    art: tuple[str, ...] = ()  # cover candidates, best first, as the library tries them (#1623)


_CANCEL_TIP = "Stop this download and take it off this list."
#: A download that resumes from disk keeps its files when it is cancelled (#991).
_CANCEL_KEEPS_TIP = (
    "Stop this download and take it off this list. What is already downloaded stays on disk, "
    "and the game page offers Resume."
)


def _button(text: str, tip: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("GhostButton")
    button.setToolTip(tip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class DownloadRowWidget(QFrame):
    """One game's line: what it is doing and the buttons that make sense for its state."""

    clicked = pyqtSignal()

    def __init__(self, profile: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.profile = profile
        self.setObjectName("Card")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # Enter or Space opens the game page
        outer = QHBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(12)

        # The game's cover, so a row is found at a glance (#1623): a placeholder until it decodes.
        self.thumb = QLabel()
        self.thumb.setFixedSize(scaled(48), scaled(64))
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setAccessibleName("Game cover")
        self.art: tuple[str, ...] | None = None  # what the thumb was last asked to show
        self._seed = profile
        self.set_art(None)
        outer.addWidget(self.thumb, 0, Qt.AlignmentFlag.AlignVCenter)

        left = QVBoxLayout()
        left.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.title_label = OneLineLabel()
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setStyleSheet("font-weight: 700; font-size: 14px;")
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
        left.addWidget(self.bar)
        # The transfer text gets its own line: its changing width must not resize the bar
        # from tick to tick (it jiggled). It elides like the others.
        self.eta_label = OneLineLabel()
        self.eta_label.setObjectName("Muted")
        self.eta_label.setTextFormat(Qt.TextFormat.PlainText)
        left.addWidget(self.eta_label)
        outer.addLayout(left, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.pause_btn = _button(
            "Pause", "Stop for now. Everything downloaded so far is kept, and Resume carries on."
        )
        self.resume_btn = _button("Resume", "Carry on from what is already downloaded.")
        self.next_btn = _button("Download next", "Move this game to the front of the line.")
        self.now_btn = _button(
            "Download now",
            "Pause the download that is running, start this one, and carry on with the other "
            "afterwards. Nothing already downloaded is lost.",
        )
        self.cancel_btn = _button("Cancel", _CANCEL_TIP)
        self.update_btn = _button(tr("Update"), tr("Update this game"))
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
        """Show ``pixmap`` rounded in the thumb, or the game's placeholder when it is ``None``."""
        size = self.thumb.size()
        self.thumb.setPixmap(
            cover_pixmap(pixmap, size.width(), size.height(), self._seed, radius=scaled(6))
        )

    def apply(self, row: DownloadRow) -> None:
        runner = row.operation == "runner"
        # A runner a game needs is indented under that game's row and drawn a little smaller.
        left = scaled(44) if row.parent_profile else 16
        vertical = 8 if runner else 12
        self.layout().setContentsMargins(left, vertical, 16, vertical)
        self.thumb.setVisible(not runner)
        self.title_label.setStyleSheet(
            f"font-weight: 700; font-size: {12 if runner else 14}px;"
        )
        self._seed = row.title or row.profile
        self.title_label.setText(row.title)  # OneLineLabel owns its elided-only tooltip
        self.setAccessibleName(
            f"{row.title}: runner download"
            if runner
            else f"{row.title}: open the game page"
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
                f"{_operation_word(row.operation)} · "
                "Paused. Everything downloaded so far is kept."
            )
        # Reserve progress space so a click does not move the rows below this one.
        for label in (self.bar, self.eta_label):
            policy = label.sizePolicy()
            policy.setRetainSizeWhenHidden(row.operation == "update")
            label.setSizePolicy(policy)
        self.bar.setVisible(running)
        self.eta_label.setVisible(running)
        if running:
            self.set_progress(row.fraction, row.detail, row.eta)
        self.pause_btn.setVisible((running or waiting) and row.can_pause)
        self.resume_btn.setVisible(paused)
        self.next_btn.setVisible(waiting and row.ahead > 0)
        self.now_btn.setVisible(waiting and row.can_now)
        # Nothing here can stop or resume another process's job; the lock would refuse it.
        self.cancel_btn.setVisible(not available and row.state not in ("finished", "elsewhere"))
        self.cancel_btn.setToolTip(
            row.cancel_tip
            or (_CANCEL_KEEPS_TIP if (row.can_pause or paused) else _CANCEL_TIP)
        )

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)  # OneLineLabel owns its elided-only tooltip

    def set_progress(self, fraction: float | None, detail: str, eta: str) -> None:
        if fraction is None:
            self.bar.setRange(0, 0)  # busy: nothing measurable yet
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(max(0, min(100, int(round(fraction * 100)))))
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

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: dict[str, DownloadRowWidget] = {}
        self._last_rows: dict[str, DownloadRow] = {}
        self._images = ImageLoader(capacity=32, parent=self)
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 18)
        root.setSpacing(6)
        kicker = QLabel("DOWNLOADS")
        kicker.setObjectName("Section")
        root.addWidget(kicker)
        title = QLabel("Downloads")
        title.setObjectName("Title")
        heading = QHBoxLayout()
        heading.addWidget(title, 1)
        self.update_all_btn = _button(tr("Update all"), tr("Queue all available updates"))
        policy = self.update_all_btn.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.update_all_btn.setSizePolicy(policy)
        self.update_all_btn.hide()
        heading.addWidget(self.update_all_btn)
        root.addLayout(heading)
        subtitle = QLabel(
            "Game downloads and Proton runners. Installs, updates and repairs run one "
            "at a time."
        )
        subtitle.setObjectName("Subtitle")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)
        root.addSpacing(10)

        self.empty_title = QLabel("Nothing downloading")
        self.empty_title.setStyleSheet("font-weight: 700; font-size: 15px;")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.empty_label = QLabel(
            "No downloads right now. Install a game from the Store or the Library; installs, "
            "updates and repairs show up here while they run."
        )
        self.empty_label.setObjectName("Muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        root.addSpacing(scaled(40))
        root.addWidget(self.empty_title)
        root.addWidget(self.empty_label)
        self._empty_gap = root.itemAt(root.count() - 3)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        self._list = QVBoxLayout(content)
        self._list.setContentsMargins(0, 0, 0, 0)
        self._list.setSpacing(10)
        self._list.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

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
                self._wire(widget, row.profile)
                self._rows[row.profile] = widget
            if self._last_rows.get(row.profile) != row:
                widget.apply(row)
                self._request_art(widget, row.art)
            if self._list.itemAt(index).widget() is not widget:
                self._list.insertWidget(index, widget)
                widget.show()
        self._last_rows = current
        self.empty_title.setVisible(not rows)
        self.empty_label.setVisible(not rows)
        gap = self._empty_gap.spacerItem() if self._empty_gap is not None else None
        if gap is not None:
            gap.changeSize(0, scaled(40) if not rows else 0)
            self.layout().invalidate()

    def _request_art(self, widget: DownloadRowWidget, art: tuple[str, ...]) -> None:
        """Decode the row's cover in the background, once per change of its candidates."""
        if widget.art == art:
            return  # progress ticks re-apply rows; the cover has not changed
        widget.art = art
        if not art:
            widget.set_art(None)
            return
        size = widget.thumb.size()

        def apply(pixmap: QPixmap | None) -> None:
            if self._rows.get(widget.profile) is widget and widget.art == art:
                widget.set_art(pixmap)

        self._images.request(list(art), size.width(), size.height(), apply, cover=True)

    def wait_for_art(self, timeout_ms: int = 5000) -> None:
        """Wait for pending cover decodes (tests)."""
        self._images.wait(timeout_ms)

    def _wire(self, widget: DownloadRowWidget, profile: str) -> None:
        if profile.startswith("predownload:"):
            name = profile.removeprefix("predownload:")
            widget.clicked.connect(lambda: self.open_requested.emit(name))
            for button, action in (
                (widget.update_btn, "start"), (widget.pause_btn, "pause"),
                (widget.resume_btn, "resume"), (widget.cancel_btn, "cancel"),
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
