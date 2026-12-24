# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game page: hero header, status, the one primary action, progress and log.

This widget renders state and forwards user intent as signals; it never calls a
backend itself. The main window owns the :class:`BackendController` and wires
those signals to workers.
"""

from __future__ import annotations

import time as time  # noqa: E402, F401
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

# Names that tests and callers reach through this module; the code using them moved to
# game_view_parts/ (#1248). Re-exported so ``game_view.X`` is the same object.
from PyQt6.QtWidgets import QMessageBox as QMessageBox  # noqa: E402, F401

from ..core import fstype, pairedstorage, safetycheck, storecatalog
from ..core.backends import (
    Status,
    install_choice_label,
    page_notice,
)
from ..core.eta import EtaEstimator, SpeedMeter
from ..core.news import CREDIT
from . import i18n
from .controls import (
    ActionButton,
    FactLabel,
    FlatCombo,
    MoreButton,
    ScrollHandle,
    ToggleSwitch,
    WrapLabel,
    round_menu,
)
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
    NewsStrip,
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
from .game_view_parts.widgets import (  # noqa: F401 - widget compatibility
    _BANNER_H,
    _LONG_WORD,
    _LONG_WORD_RE,
    _ZWSP,
    FIRST_SCREEN_PEEK,
    BannerStrip,
    HeroCard,
    _BannerCard,
    _GamePage,
    _NotifyLabel,
    breakable,
)
from .images import ImageLoader
from .library import FlowLayout, backend_label, profile_art_candidates, profile_title
from .links import open_external
from .theme import cover_pixmap, scaled, set_state_property, svg_icon

#: Backends whose label ("Steam game", "Wine / Proton game") adds nothing on the game page.
_SELF_EVIDENT_BACKENDS = frozenset({"steam", "wine"})


#: Room kept below the first screen while the output is open.
_OUTPUT_ROOM = 320
#: The art is decoded once at this size and cropped to the window from there.
HERO_ART_SIZE = (3840, 1440)
#: Longest text line, side margin below the first screen and action button height (px).
_COPY_WIDTH, _SIDE_MARGIN, _ACTION_H = 760, 56, 60
#: The first screen's own margins: left, top, right, bottom.
_HERO_MARGINS = (56, 24, 48, 48)


#: The height of the line with the switches and choices.
_SWITCH_LINE_H = 24


def _line_sized(button: QPushButton) -> None:
    """The small look of a button on the switch line: the page's padding would hide its text."""
    button.setProperty("inline", True)
    button.setFixedHeight(scaled(_SWITCH_LINE_H))


def _capped(widget: QWidget) -> QHBoxLayout:
    """A row for a widget with a maximum width, which must not cap the whole page.

    In a column the narrowest maximum holds for the column too: the page then drew in from
    both sides, moving every button, whenever such a widget came into view.
    """
    row = QHBoxLayout()
    row.setSpacing(0)
    row.addWidget(widget, 1)
    row.addStretch(0)
    return row


def _choice_box(label: QLabel, *widgets: QWidget) -> QWidget:
    """A label with its choice, one item of the switch line; hidden until it has a use."""
    box = QWidget()
    row = QHBoxLayout(box)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    label.setObjectName("SwitchLabel")
    for widget in (label, *widgets):
        widget.setVisible(False)
        row.addWidget(widget)
    box.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    # As the switches beside it: the line never changes height.
    box.setFixedHeight(scaled(_SWITCH_LINE_H))
    box.setVisible(False)
    return box


@dataclass
class GameSnapshot:
    """Last rendered state for one profile, replayed instantly on a switch."""

    status: Status | None = None
    news: Any = None
    media: dict | None = None
    qr: str | None = None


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
    update_requested = pyqtSignal()  # a known issue's "Update Nadare" (its ``fixed_in``)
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
    remove_prefix_requested = pyqtSignal(str)  # profile name: Remove with the prefix ticked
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
        self._news_tiles = 0  # how many small articles fit on the first screen
        self._peek = 0  # how much of the page below shows under the first screen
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
        self._predownload_paused = False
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
        # The page height depends on its width (16:9 thumbnails, wrapped titles), so an
        # as-needed bar can flip on and off with each resize it causes and recurse until the
        # stack overflows. No bar in the layout at all: a thin handle is drawn over the page.
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll)
        self.scroll_handle = ScrollHandle(self.scroll)

        content = _GamePage(self)
        content.setObjectName("Page")
        self.scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- first screen: the key art, with everything else laid over it ---
        # The warnings sit at its top, the title and actions at its foot. Its height
        # follows the window (``_sync_first_screen``), so PLAY never moves with the news.
        hero = HeroCard()
        self.hero = hero
        first = QVBoxLayout(hero)
        first.setContentsMargins(*_HERO_MARGINS)
        first.setSpacing(12)
        # The rail leads back to the library; from the keyboard Alt+Left does.
        back = QShortcut(QKeySequence(QKeySequence.StandardKey.Back), self)
        back.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        back.activated.connect(self.back_requested.emit)
        self.settings = QPushButton()
        self.settings.setObjectName("GhostButton")
        self.settings.setIcon(svg_icon("gear", scaled(24)))
        self.settings.setIconSize(QSize(scaled(24), scaled(24)))
        self.settings.setAccessibleName(i18n.tr("Settings"))
        self.settings.setToolTip(i18n.tr("Settings"))
        self.settings.clicked.connect(self.settings_requested.emit)
        # Move and Remove used to be three levels down in Settings.
        self.more_button = MoreButton(i18n.tr("More"))
        self.more_button.setObjectName("GhostButton")
        self.more_button.setAccessibleName("More")
        self.more_button.setToolTip(
            i18n.tr("Manage game files, safety checks and shortcuts")
        )
        self.more_menu = QMenu(self.more_button)
        self.more_menu.setToolTipsVisible(True)
        round_menu(self.more_menu)
        # While the primary says UPDATE this action plays the installed version instead, so
        # the page never shows two Update buttons and a failing update check never locks
        # the game (#1907). ``_refresh_actions`` sets its text and what it does.
        self.update_btn = self.more_menu.addAction("Update")
        self._update_btn_op = "update"
        self.update_btn.triggered.connect(lambda: self.action_requested.emit(self._update_btn_op))
        # The checks share one entry, so More stays short enough to read at a glance.
        self.check_menu = self.more_menu.addMenu(i18n.tr("Check and repair"))
        self.check_menu.setToolTipsVisible(True)
        round_menu(self.check_menu)
        self.verify = self.check_menu.addAction("Check game files")
        self.verify.setToolTip(
            "Compares the installed game files with the official list. "
            "Does not change or download anything."
        )
        self._verify_tip = self.verify.toolTip()
        self.verify.triggered.connect(lambda: self.action_requested.emit("verify"))
        self.quick_check_btn = self.check_menu.addAction(i18n.tr("Quick check"))
        self.quick_check_btn.setToolTip(
            i18n.tr(
                "Checks that every game file is there at its expected size, in seconds. "
                "Does not compare contents: use Check game files for that."
            )
        )
        self._quick_check_tip = self.quick_check_btn.toolTip()
        self.quick_check_btn.triggered.connect(lambda: self.action_requested.emit("verify_quick"))
        self.quick_check_btn.setVisible(False)
        self.repair_btn = self.check_menu.addAction("Repair files")
        self.repair_btn.setToolTip(
            "Re-check every game file and re-download the ones that are missing or damaged"
        )
        self._repair_tip = self.repair_btn.toolTip()
        self.repair_btn.triggered.connect(lambda: self.action_requested.emit("repair"))
        self.safety = self.check_menu.addAction(i18n.tr("Safety check"))
        self.safety.setToolTip(
            i18n.tr(
                "Looks for signs of known attacks in this game's files. "
                "It only reads: nothing is changed or uploaded."
            )
        )
        self.safety.triggered.connect(lambda: self.safety_check_requested.emit(self._profile))
        # Seldom needed, and Open logs beside LAUNCH offers it too.
        self.report = self.more_menu.addAction(i18n.tr("Report a problem"))
        self.report.triggered.connect(lambda: self.report_requested.emit(self._profile))
        self.more_menu.addSeparator()
        self.more_menu.addAction("Move game…").triggered.connect(
            lambda: self.move_requested.emit(self._profile)
        )
        self.more_menu.addAction("Uninstall or remove…").triggered.connect(
            lambda: self.remove_requested.emit(self._profile)
        )
        # App menu / desktop / Steam (#1759, #2342) share one entry, as the checks do. Each
        # label says what a click does now.
        self.more_menu.addSeparator()
        self.shortcut_menu = self.more_menu.addMenu(i18n.tr("Shortcuts"))
        self.shortcut_menu.setToolTipsVisible(True)
        round_menu(self.shortcut_menu)
        self.menu_shortcut_action = self.shortcut_menu.addAction(i18n.tr("Add to app menu"))
        self.menu_shortcut_action.triggered.connect(lambda: self._emit_shortcut("menu"))
        self.desktop_shortcut_action = self.shortcut_menu.addAction(i18n.tr("Add to desktop"))
        self.desktop_shortcut_action.triggered.connect(lambda: self._emit_shortcut("desktop"))
        self.steam_shortcut_action = self.shortcut_menu.addAction(i18n.tr("Add to Steam"))
        self.steam_shortcut_action.setToolTip(i18n.tr("As a non-Steam game; Steam must be closed"))
        self.steam_shortcut_action.triggered.connect(lambda: self._emit_shortcut("steam"))
        self._shortcut_present = {"menu": False, "desktop": False, "steam": False}
        self.more_menu.aboutToShow.connect(self._refresh_shortcut_actions)
        self.more_button.setMenu(self.more_menu)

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
        first.addWidget(self.safety_banner)

        # ---- a Wine prefix from before #2544 on NTFS: remove the game, then add it again ----
        self.ntfs_banner = QFrame()
        self.ntfs_banner.setObjectName("Banner")
        ntfs_row = QHBoxLayout(self.ntfs_banner)
        ntfs_row.setContentsMargins(18, 8, 12, 8)
        ntfs_row.setSpacing(10)
        self.ntfs_banner_label = QLabel("")
        self.ntfs_banner_label.setWordWrap(True)
        ntfs_row.addWidget(self.ntfs_banner_label, 1)
        self.ntfs_remove_button = QPushButton(i18n.tr("Uninstall or remove…"))
        self.ntfs_remove_button.setObjectName("GhostButton")
        self.ntfs_remove_button.clicked.connect(
            lambda: self.remove_prefix_requested.emit(self._profile)
        )
        ntfs_row.addWidget(self.ntfs_remove_button)
        self.ntfs_banner.setVisible(False)
        first.addWidget(self.ntfs_banner)

        first.addStretch(1)

        # ---- title, facts and actions ----------------------------------------
        hero_layout = QHBoxLayout()
        hero_layout.setSpacing(32)
        main = QVBoxLayout()
        main.setSpacing(0)
        main.addStretch(1)  # beside a taller cover the lines stay together, at its foot
        copy = QVBoxLayout()
        copy.setSpacing(14)
        self.title = QLabel("")
        self.title.setObjectName("HeroTitle")
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        copy.addWidget(self.title)

        # One line of plain facts with dots between them, painted by the hero.
        meta_row = FlowLayout(spacing=scaled(24), row_spacing=scaled(6))
        self.meta_row = meta_row
        self.badge = FactLabel("")
        self.sandbox_pill = FactLabel("SANDBOX")
        set_state_property(self.sandbox_pill, "info")
        self.sandbox_pill.setToolTip(_SANDBOX_TIP)
        self.build_label = FactLabel("")  # which build, for a game that has more than one
        self.backend_label = FactLabel("")
        self.version_label = FactLabel("")
        # The resource quality a game was installed with (WuWa SD/HD/UHD, #990).
        self.choice_label = FactLabel("")
        self.choice_label.setToolTip("Change it in Settings → Game options.")
        self.account_label = FactLabel("")
        for fact in (
            self.badge,
            self.build_label,
            self.sandbox_pill,
            self.backend_label,
            self.version_label,
            self.choice_label,
            self.account_label,
            self._build_maintenance_pill(),  # from the publisher's news (#2155)
        ):
            fact.setObjectName("Fact")
            meta_row.addWidget(fact)
        for fact in (self.sandbox_pill, self.choice_label, self.account_label):
            fact.setVisible(False)
        copy.addLayout(meta_row)

        # One line, elided, with the whole step in the tooltip (#1737): a wrapped
        # status used to draw two lines inside one line of height and clip both.
        self.detail_label = OneLineLabel("")
        self.detail_label.setObjectName("HeroLine")
        copy.addWidget(self.detail_label, 0, Qt.AlignmentFlag.AlignLeft)

        # What the player has to know before installing: one short line, for few games.
        self.notice_label = WrapLabel("")
        self.notice_label.setObjectName("HeroLine")
        self.notice_label.setWordWrap(True)
        self.notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self.notice_label.setVisible(False)
        self._notice_kind = ""
        copy.addLayout(_capped(self.notice_label))
        # Known issues: the project's notices for this game (#2093).
        copy.addWidget(self._build_known_issues())

        self.primary = ActionButton("PLAY")
        self.primary.setObjectName("Primary")
        self.primary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary.setMinimumWidth(scaled(190))
        self.primary.setFixedHeight(_ACTION_H)
        self.primary.clicked.connect(self._on_primary)
        # Like Steam: the big button says PLAYING and a small x ends the session.
        self.stop_button = QPushButton("\u2715")
        self.stop_button.setObjectName("StopButton")  # solid over the art (user sim r2v 015)
        self.stop_button.setAccessibleName("Stop game")
        self.stop_button.setToolTip("Stop game")
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setFixedSize(_ACTION_H, _ACTION_H)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.stop_button.setVisible(False)

        # A text action above Play becomes a plain receipt when the files are ready (#2583).
        self.predownload_btn = QPushButton()
        self.predownload_btn.setObjectName("PredownloadLink")
        self.predownload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.predownload_btn.clicked.connect(self._on_predownload_clicked)
        self.predownload_btn.hide()
        copy.addWidget(self.predownload_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.predownload_ready_label = QLabel()
        self.predownload_ready_label.setTextFormat(Qt.TextFormat.PlainText)
        self.predownload_ready_label.setWordWrap(True)
        self.predownload_ready_label.hide()
        copy.addWidget(self.predownload_ready_label)

        # An icon, not a word: the pause symbol reads the same in every language.
        self.pause_button = QPushButton()
        self.pause_button.setIcon(svg_icon("pause", scaled(24)))
        self.pause_button.setIconSize(QSize(scaled(24), scaled(24)))
        self.pause_button.setAccessibleName("Pause")
        self.pause_button.setObjectName("GhostButton")
        self.pause_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_button.setToolTip(
            "Stop for now. Everything downloaded so far is kept, and Resume carries on from there."
        )
        self.pause_button.clicked.connect(self.pause_requested.emit)
        self.pause_button.setVisible(False)

        # A paused download has no CANCEL on the primary (it reads RESUME): give it its own way out.
        self.cancel_paused_button = QPushButton("Stop download")
        self.cancel_paused_button.setObjectName("GhostButton")
        self.cancel_paused_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_paused_button.setToolTip(
            "Stop this download instead of resuming it. What is already downloaded stays on disk."
        )
        self.cancel_paused_button.clicked.connect(self.cancel_requested.emit)
        self.cancel_paused_button.setVisible(False)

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
        actions = FlowLayout(spacing=18, row_spacing=12)
        self.actions_row = actions
        self.login = QPushButton("Log in")
        self.login.setObjectName("GhostButton")
        self.login.clicked.connect(lambda: self.action_requested.emit("login"))
        self.login.setVisible(False)
        self.logout = QPushButton("Log out")
        self.logout.setObjectName("GhostButton")
        self.logout.clicked.connect(lambda: self.action_requested.emit("logout"))
        self.logout.setVisible(False)
        self._account_supported = False
        self.steam_setup_btn = QPushButton("Set up")
        self.steam_setup_btn.setObjectName("GhostButton")
        self.steam_setup_btn.setToolTip(
            "Checks this Steam game and fixes what is missing: video support, a prefix "
            "component, an optional runner. Asks before changing anything."
        )
        self.steam_setup_btn.setVisible(False)
        self.steam_setup_btn.clicked.connect(self.steam_setup_requested.emit)
        self.logs = QPushButton("Open logs")
        self.logs.setObjectName("GhostButton")
        self.logs.clicked.connect(self._open_logs)
        actions.addWidget(self.primary)
        actions.addWidget(self.stop_button)
        for button in (
            self.pause_button,
            self.cancel_paused_button,
            self.steam_setup_btn,
            self.logs,
            self.settings,
            self.more_button,
            # Last: it comes, goes and changes its text, and nothing may move for that.
            self.login,
            self.logout,
        ):
            button.setProperty("action", True)  # the page-sized look of the row beside PLAY
            button.setFixedHeight(_ACTION_H)
            actions.addWidget(button)
        self.settings.setFixedWidth(_ACTION_H)
        self.pause_button.setFixedWidth(_ACTION_H)

        self.safety_status = WrapLabel("")
        self.safety_status.setObjectName("Muted")
        self.safety_status.setWordWrap(True)
        self.safety_status.setVisible(False)
        copy.addLayout(_capped(self.safety_status))

        # Above the buttons, so a starting operation never moves them under the pointer.
        progress_frame = QFrame()
        progress_frame.setObjectName("ProgressStrip")
        progress_layout = QVBoxLayout(progress_frame)
        progress_layout.setContentsMargins(20, 14, 20, 18)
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
        # The output opens below the first screen, so its switch is here as well.
        self.progress_output = QPushButton(i18n.tr("Show output"))
        self.progress_output.setObjectName("StripLink")
        self.progress_output.setCursor(Qt.CursorShape.PointingHandCursor)
        self.progress_output.clicked.connect(self._toggle_console)
        step_row.addWidget(self.progress_output, 0, Qt.AlignmentFlag.AlignRight)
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
        progress_frame.setMaximumWidth(scaled(_COPY_WIDTH))
        copy.addLayout(_capped(progress_frame))
        self._sync_progress_frame()

        main.addLayout(copy)
        main.addSpacing(30)
        # The buttons and switches.
        controls = QVBoxLayout()
        controls.setSpacing(12)
        controls.addStretch(1)
        controls.addLayout(actions)
        self._switch_gap = QSpacerItem(0, 16, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        controls.addItem(self._switch_gap)
        main.addLayout(controls)

        self.switch_row = FlowLayout(spacing=36, row_spacing=12)
        controls.addLayout(self.switch_row)
        self.remember = ToggleSwitch(_REMEMBER_TEXT)
        self.remember.setToolTip(_REMEMBER_TIP)
        self.remember.setVisible(False)
        self.remember.clicked.connect(self._on_remember_clicked)
        self.switch_row.addWidget(self.remember)

        self.sandbox = ToggleSwitch("Sandbox")
        self.sandbox.setToolTip(_SANDBOX_TIP)
        self.sandbox.setVisible(False)
        self.sandbox.clicked.connect(self._on_sandbox_clicked)
        self.switch_row.addWidget(self.sandbox)
        self.page_switches: dict[str, QCheckBox] = {}

        # The English patch (#1866): on means the patched files are in the install.
        self.patch_switch = ToggleSwitch("English patch (KiboTL, unofficial)")
        self.patch_switch.setToolTip(_PATCH_TIP)
        self.patch_switch.setVisible(False)
        self.patch_switch.clicked.connect(self._on_patch_clicked)
        self.switch_row.addWidget(self.patch_switch)
        self.patch_update_btn = QPushButton(i18n.tr("Update patch"))
        self.patch_update_btn.setObjectName("GhostButton")
        _line_sized(self.patch_update_btn)
        self.patch_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.patch_update_btn.setToolTip(_PATCH_UPDATE_TIP)
        self.patch_update_btn.setVisible(False)
        self.patch_update_btn.clicked.connect(self._on_patch_update_clicked)
        self.switch_row.addWidget(self.patch_update_btn)

        # The Graphics API choice for the games marked for it (#2219): the Settings value.
        self.graphics_label = QLabel(i18n.tr("Graphics API"))
        self.graphics_combo = FlatCombo()
        self.graphics_label.setBuddy(self.graphics_combo)
        self.graphics_combo.currentIndexChanged.connect(self._on_graphics_index_changed)
        self.graphics_box = _choice_box(self.graphics_label, self.graphics_combo)
        self.switch_row.addWidget(self.graphics_box)

        # The Language choice (#2054): translations from third-party patchers, each run after
        # its own notice.
        self.language_label = QLabel(i18n.tr("Language"))
        self.language_combo = FlatCombo()
        self.language_label.setBuddy(self.language_combo)
        self.language_combo.currentIndexChanged.connect(self._on_language_picked)
        self.external_btn = QPushButton("")
        self.external_btn.setObjectName("GhostButton")
        _line_sized(self.external_btn)
        self.external_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.external_btn.clicked.connect(self._on_external_clicked)
        self.language_box = _choice_box(
            self.language_label, self.language_combo, self.external_btn
        )
        self.switch_row.addWidget(self.language_box)

        # Why the patch is not active, e.g. the game updated itself to another build (#1894).
        self.patch_note = QLabel("")
        self.patch_note.setObjectName("HeroLine")
        self.patch_note.setWordWrap(True)
        self.patch_note.setVisible(False)
        controls.addWidget(self.patch_note)

        # Below the button and wrapped: the lines say what to do next and run long (rc3).
        self.external_status = QLabel("")
        self.external_status.setObjectName("HeroLine")
        self.external_status.setWordWrap(True)
        # It can carry a reason from the index (#2060): text only, never markup.
        self.external_status.setTextFormat(Qt.TextFormat.PlainText)
        self.external_status.setVisible(False)
        controls.addWidget(self.external_status)
        # The site's guide to the flow: the tools' guide_url, set by
        # _apply_external_row. Opened by _open_external (http(s) only), never by Qt itself.
        self.language_guide = QLabel("")
        self.language_guide.setObjectName("HeroLine")
        self.language_guide.setTextFormat(Qt.TextFormat.RichText)
        self.language_guide.setOpenExternalLinks(False)
        self.language_guide.setWordWrap(True)
        # Looked up at click time, like the notice's links, so a patched opener is honoured.
        self.language_guide.linkActivated.connect(lambda url: self._open_external(url))
        self.language_guide.setVisible(False)
        controls.addWidget(self.language_guide)

        hero_layout.addLayout(main, 1)

        # The newest articles, in a place of their own that is kept while there are none:
        # news that arrives late then moves neither the text nor the buttons.
        self._news_place = QWidget()
        place = QVBoxLayout(self._news_place)
        place.setContentsMargins(0, 0, 0, 0)
        self.news_strip = NewsStrip()
        self.news_strip.hide()
        place.addWidget(self.news_strip, 0, Qt.AlignmentFlag.AlignBottom)
        hero_layout.addWidget(self._news_place, 0, Qt.AlignmentFlag.AlignBottom)

        self._poster_shown = True
        self.art = QFrame()
        self.art.setObjectName("ArtFrame")
        self.art.setFixedSize(212, 268)
        art_layout = QVBoxLayout(self.art)
        art_layout.setContentsMargins(6, 6, 6, 6)
        self.art_label = QLabel()
        self.art_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        art_layout.addWidget(self.art_label)
        hero_layout.addWidget(self.art, 0, Qt.AlignmentFlag.AlignBottom)
        first.addLayout(hero_layout)

        # The scrims reach up to the first line of text, and dots go between the facts.
        hero.set_text_block(self.title, meta_row)

        # As tall as the window or as its own content, never stretched by the page below.
        hero.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root.addWidget(hero)

        # ---- below the first screen ----------------------------------------
        below = QVBoxLayout()
        self._below = below  # its margins count only while something in it shows
        below.setSpacing(16)
        root.addLayout(below, 1)

        # ---- operation banners (official media) ---------------------------
        self.banners = BannerStrip(self, loader=self.images)
        self.banners.clicked.connect(self._open_external)
        below.addWidget(self.banners)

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
        below.addWidget(self.news_frame, 1)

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
        self.console_copy = QPushButton(i18n.tr("Copy"))
        self.console_copy.setObjectName("GhostButton")
        self.console_copy.clicked.connect(self._copy_console)
        log_head.addWidget(self.console_copy)
        self.console_timeline = QPushButton(i18n.tr("Open timeline"))
        self.console_timeline.setObjectName("GhostButton")
        self.console_timeline.clicked.connect(self._open_logs)
        log_head.addWidget(self.console_timeline)
        clear = QPushButton("Clear")
        clear.setObjectName("GhostButton")
        clear.clicked.connect(self._clear_console)
        log_head.addWidget(clear)

        self.console = QPlainTextEdit()
        self.console.setObjectName("Console")
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(5000)
        self.console.setPlaceholderText("Nadare's progress messages will appear here…")
        self.console.setMinimumHeight(180)
        # Above the news: an error opens the output, and it has to be in view then.
        below.insertWidget(0, self.output_head)
        below.insertWidget(1, self.console, 1)
        # Takes the spare height only while nothing with a stretch (news, console) is shown.
        below.addStretch(0)

        self._set_console_expanded(self._console_preference)
        self._refresh_actions()

    def _set_page_notice(self, kind: str) -> None:
        self._notice_kind = kind
        self._render_notice()

    def _render_notice(self) -> None:
        """The backend's one line, only while the game is not installed."""
        notice = page_notice(self._notice_kind)
        text = notice[0] if notice else ""
        status = getattr(self, "_status", None)
        interrupted = status is not None and (status.data or {}).get("update_interrupted")
        installed = status is not None and (status.state != "not_installed" or interrupted)
        self.notice_label.setText(text)
        self.notice_label.setVisible(bool(text) and not installed)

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

    def _render_ntfs_banner(self, profile: dict[str, Any]) -> None:
        """Offer Remove for a game whose Wine prefix is on NTFS (#2544).

        Such a prefix still launches, but Windows can break it, and Nadare has no safe way
        to move it: the player removes the game and adds it again, which now splits it.
        """
        prefix = str(profile.get("prefix") or "")
        if not prefix or not fstype.is_ntfs(prefix):
            self.ntfs_banner.setVisible(False)
            return
        # The prefix and game may already be on different drives (#2555).
        install = profile.get("install_dir")
        if (
            install
            and pairedstorage.is_split_eligible(profile.get("backend"))
            and fstype.is_windows_format(install)
        ):
            redo = i18n.tr(
                "Remove the game with its Wine prefix, then add it again: the game files can "
                "stay where they are, and the Wine prefix goes in the Default library."
            )
        else:
            redo = i18n.tr("Remove the game, then add it again on a Linux drive.")
        self.ntfs_banner_label.setText(
            i18n.tr(
                "This game's Wine prefix is on a Windows (NTFS) drive, where it can break "
                "when Windows uses the drive."
            )
            + " "
            + redo
        )
        self.ntfs_banner.setVisible(True)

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
        self._render_ntfs_banner(profile)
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
        self._predownload_paused = False
        self._predownload_fraction = None
        self.predownload_btn.setVisible(False)
        self.predownload_ready_label.hide()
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
        title, build = storecatalog.page_name(
            str(profile.get("backend") or ""), profile_title(name, profile)
        )
        self.title.setText(title)
        self.build_label.setText(build)
        self.build_label.setVisible(bool(build))
        kind = str(profile.get("backend") or "")
        self.backend_label.setText(backend_label(kind))
        # "Steam game" and "Wine / Proton game" say what the page already shows.
        self.backend_label.setVisible(kind.strip().lower() not in _SELF_EVIDENT_BACKENDS)
        self._set_page_notice(str(profile.get("backend") or ""))
        self._render_known_issues()
        self.version_label.setText("")
        self.version_label.setVisible(False)  # an empty fact would still get a dot
        self.version_label.setToolTip("")
        choice = install_choice_label(kind, profile)
        self.choice_label.setText(choice)
        self.choice_label.setVisible(bool(choice))
        page_art = self._page_art(profile, snapshot)
        if not page_art:
            self.hero.set_source(None)
            self._show_poster(True)  # until this game's hero art lands, the poster is the art
        # With a picture on disk the last page's stays until it is decoded, a moment later:
        # an empty page in between is a flash.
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
                self.set_media(page_art, snapshot.media.get("banners") or [])
            if snapshot.qr:
                self._show_qr(snapshot.qr)
        if page_art and (snapshot is None or snapshot.media is None):
            self.set_media(page_art)  # the lookup may still bring a newer one, and the banners
        self._refresh_actions()

    @staticmethod
    def _page_art(profile: dict[str, Any], snapshot: GameSnapshot | None) -> str | None:
        """What the last lookup found, or before the first one the picture already on disk."""
        if snapshot is not None and snapshot.media is not None:
            return snapshot.media.get("hero")
        from ..core import artwork

        try:
            found = artwork.page_art(profile)
        except Exception:  # noqa: BLE001 - the lookup that follows still brings the art
            return None
        return str(found) if found is not None else None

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
                        self._show_poster(True)
                        return
                    self.hero.set_source(pixmap)
                    self._show_poster(False)
                except RuntimeError:
                    return  # the widget was destroyed while the decode was pending

            self.images.request([str(hero_path)], *HERO_ART_SIZE, apply, crop=False)
        else:
            self.hero.set_source(None)
            self._show_poster(True)
        self.banners.set_banners(list(banners or []))

    def wait_for_images(self, timeout_ms: int = 5000) -> None:
        """Block until scheduled image decodes have delivered their callbacks."""
        self.images.wait(timeout_ms)

    def set_predownload_progress(
        self, active: bool, fraction: float | None = None, *, paused: bool = False
    ) -> None:
        """Show a predownload running beside the normal page, without disabling Play."""
        self._predownload_running = active
        self._predownload_paused = paused
        self._predownload_fraction = fraction if active else None
        self._refresh_predownload_button()

    def _on_predownload_clicked(self) -> None:
        if self._predownload_running:
            self.predownload_cancel_requested.emit()
        else:
            self.predownload_requested.emit()

    def _refresh_predownload_button(self) -> None:
        """A paused predownload retains its own action and leaves Play available (#2583)."""
        version = self._predownload_version
        self.predownload_ready_label.hide()
        if self._predownload_running:
            text = f"Predownloading {version}…" if version else "Predownloading…"
            if self._predownload_fraction is not None:
                percent = int(self._predownload_fraction * 100)
                text = f"{text} {percent}%"
            self.predownload_btn.setText(f"{text} · Stop")
            self.predownload_btn.setToolTip(
                "Click to stop. What is downloaded so far is kept."
            )
            self.predownload_btn.setEnabled(True)
            self.predownload_btn.setVisible(True)
        elif not version:
            self.predownload_btn.setVisible(False)
        elif self._predownload_ready:
            self.predownload_btn.hide()
            self.predownload_ready_label.setText(f"{version} ready, installs when it releases")
            self.predownload_ready_label.show()
        else:
            paused = self._paused_op is not None
            busy = self._busy_op not in (None, "launch", "stop")
            if self._predownload_paused:
                text, action = f"{version} predownload paused", "Resume"
            else:
                text, action = f"{version} is available early", "Download now"
            self.predownload_btn.setText(text if paused or busy else f"{text} · {action}")
            if paused:
                self.predownload_btn.setToolTip(
                    i18n.tr("Resume or cancel the paused download first.")
                )
            elif busy:
                self.predownload_btn.setToolTip(
                    i18n.tr("Wait for the current operation to finish before predownloading.")
                )
            elif self._predownload_paused:
                self.predownload_btn.setToolTip(
                    i18n.tr("Resume from the files already downloaded.")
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
    def _sync_first_screen(self) -> None:
        """Fit the hero to the window, leaving the top of what is below it in view."""
        if getattr(self, "console", None) is None:
            return
        width, height = self.width(), self.height()
        left, _top, right, _bottom = _HERO_MARGINS
        # The smallest window keeps every action on one line, without the cover beside them.
        tight = width < scaled(860)
        self.art.setVisible(self._poster_shown and not tight)
        room = width - left - right - (0 if self.art.isHidden() else self.art.width() + 32)
        for widget in (self.notice_label, self.safety_status):
            widget.setMaximumWidth(scaled(_COPY_WIDTH))
        self._news_tiles = NewsStrip.count_for(room - scaled(_COPY_WIDTH) - 32)
        self._news_place.setVisible(self._news_tiles > 0)
        self._news_place.setFixedWidth(NewsStrip.width_for(self._news_tiles))
        self._sync_news_strip()
        self.primary.setMinimumWidth(scaled(164 if tight else 190))
        self.actions_row.set_spacing(10 if tight else 18)
        # A window without room for the small news shows the top of the page below instead.
        # The cover is left out of that: it goes when the art arrives, and nothing may move.
        fits = NewsStrip.count_for(width - left - right - scaled(_COPY_WIDTH) - 32) > 0
        self._peek = 0 if fits else FIRST_SCREEN_PEEK
        below = self._peek
        if not self.console.isHidden():
            below = _OUTPUT_ROOM
        self.hero.setMinimumHeight(max(0, height - below))
        parts = (self.output_head, self.console, self.banners, self.news_frame)
        edge = 0 if all(part.isHidden() for part in parts) else 20
        self._below.setContentsMargins(left, edge, right, edge)

    def art_height(self) -> int:
        """The art runs on under the strip of the page below that shows in a narrow window."""
        return self.hero.height() + self._peek

    def paint_art_beside(self, painter: QPainter, width: int, offset: int) -> bool:
        """Paint the ``width`` px of art left of the page, for the icon rail over it.

        ``offset`` is how far the page's top is below the rail's. ``False``: there is no art.
        """
        if not self.hero.has_art() or self.hero.art_inset != width:
            return False
        painter.save()
        painter.translate(0, offset - self.scroll.verticalScrollBar().value())
        self.hero._paint_art(painter, self.scroll.viewport().width() + width, self.art_height())
        painter.restore()
        return True

    def _sync_news_strip(self) -> None:
        """The small news follows the news section: hidden while an operation runs."""
        shown = self._news_shown and self._busy_op is None
        self.news_strip.show_first(self._news_tiles if shown else 0)

    def _show_poster(self, shown: bool) -> None:
        """The cover stands in for the art until the game has any."""
        self._poster_shown = shown
        self._sync_first_screen()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._sync_first_screen()
        self.issue_popup.reposition()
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
