# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The window shell: a sidebar plus library, per-game and settings pages.

``MainWindow`` is the only object that knows about both the UI and the backend
controller. It never calls a backend method directly — every request goes through
:class:`~nadare.gui.workers.BackendController`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PyQt6.QtCore import (
    QEvent,
    QPoint,
    Qt,
    QThreadPool,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QDesktopServices as QDesktopServices

# Names that tests and callers reach through this module; the code that uses them moved to
# main_window_parts/ (#1248). Re-exported so ``main_window.X`` is still the same object.
from PyQt6.QtGui import QPainter, QPixmap  # noqa: E402
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtWidgets import QDialog as QDialog  # noqa: E402

from .. import __version__
from ..core import (
    autoupdate,
    channel,
    gamefacts,
    gamesandbox,
    pending,
    process,
    runlog,
    safetycheck,
    selfupdate,
    steamstore,
    storage,
    storeicons,
)
from ..core import backends as core_backends  # noqa: E402, F401
from ..core import libraries as core_libraries
from ..core import secrets as secrets  # noqa: E402
from ..core import shortcuts as shortcuts  # noqa: E402
from ..core.backends import (
    PAGE_UPDATE_CHECK_INTERVAL,
    supports_hero,
    supports_login,
    supports_news,
    supports_remember_me,
)
from ..core.backends import Status as Status  # noqa: E402
from ..core.config import Config
from ..core.directkinds import DIRECT_KINDS
from ..core.eta import EtaEstimator, format_eta
from ..core.events import Event
from . import i18n, notify, steam_setup, steam_wiring
from .ambient import Ambient, PageStack
from .banner import InfoBanner
from .downloads_page import DownloadRow, DownloadsPage, downloads_label
from .game_view import GameSnapshot, GameView
from .icon_tiles import icon_candidates
from .images import ImageLoader
from .library import LibraryPage, profile_art_candidates, profile_title, recent_art_candidates
from .main_window_parts.accounts import (
    AccountsMixin,
)
from .main_window_parts.autoupdate import AutoUpdateMixin
from .main_window_parts.banners import (
    BannersMixin,
    graphics_banner_text,
)
from .main_window_parts.cleanup import (
    CleanupMixin,
)
from .main_window_parts.confirm import (
    NOTICE_OPERATIONS,
    UNOFFICIAL_OPERATIONS,
    ConfirmMixin,
    download_folder,
)
from .main_window_parts.downloads import RunnerDownloadsMixin
from .main_window_parts.found_copies import (
    FoundCopiesMixin,
)
from .main_window_parts.operations import (
    _OPERATION_LABELS,
    _REPLAY_EVENTS,
    REPROBE_OPERATIONS,
    SILENT_OPERATIONS,
    UNCANCELLABLE_OPERATIONS,
    OperationsMixin,
    _status_error_text,
    _unknown_backend_message,
)
from .main_window_parts.predownload import (
    PredownloadMixin,
)
from .main_window_parts.probes import (
    PROBE_ROUND_MAX_AGE,
    STARTUP_PROBE_LIMIT,
    STARTUP_PROBE_TIMEOUT,
    ProbesMixin,
)
from .main_window_parts.removal import (
    RemovalMixin,
    _removal_reason_text,
)
from .main_window_parts.selfupdate import (
    SelfUpdateMixin,
    capitalised,
)
from .main_window_parts.shared import (
    DOWNLOAD_CONFIRM_BYTES,
)
from .main_window_parts.shortcuts import ShortcutsMixin, on_desktop, shortcut_state
from .main_window_parts.store_actions import (
    StoreActionsMixin,
)
from .main_window_parts.tray import TrayMixin
from .main_window_parts.window_state import (
    WindowStateMixin,
    _window_minimum,
    _window_size,
)
from .nm_paste import NetmarblePasteDialog
from .operation_presentation import OperationPresentation
from .posters import landscape_first
from .rail import WIDE_FROM, Brand, Rail, RailButton, Toast
from .safety_check import SafetyCheckSignals, SafetyCheckTask, SafetyResultDialog
from .selfupdate_flow import SelfUpdateFlow
from .settings import SettingsPage
from .sidebar import SidebarGames
from .store_flow import StoreFlow
from .terms_dialog import TermsDialog
from .theme import app_icon, apply_theme, repolish, scaled
from .workers import PAUSABLE, BackendController, InstallOverview

PAGE_LIBRARY = 0
PAGE_GAME = 1
PAGE_SETTINGS = 2
#: Appended last so the older page indexes never move.
PAGE_STORE = 3
PAGE_DOWNLOADS = 4

#: A snapshot younger than this skips the news/media refetch on a switch.
#: ``status`` always refreshes, but silently.
SNAPSHOT_TTL = 5 * 60

#: How often a visible window re-probes the game page's status (#371).
STATUS_REFRESH_INTERVAL_MS = 30_000
#: Ceiling for the retry backoff after consecutive failed status probes of one game.
STATUS_ERROR_MAX_INTERVAL_MS = 10 * 60_000
log = logging.getLogger(__name__)


def game_log_folders(profiles: Any) -> dict[str, tuple[Path | None, Path | None]]:
    """Each game's (install, prefix), for the logs the game wrote itself in the log zip."""
    from ..core import gamelogs

    return {
        name: gamelogs.folders(profile, name=name)
        for name, profile in dict(profiles).items()
        if isinstance(profile, dict)
    }


def _page_art(games: list[tuple[str, dict]], shown: str) -> tuple[str, list[str]]:
    """The first of ``games`` with art on the disk, and its files (off the GUI thread).

    ``shown`` is the game whose own settings are open: they never show another game.
    """
    name, paths = "", []
    for name, profile in games:
        # The picture without a logo first: a store's wide art has the game's name in it.
        paths = []
        for candidates in (profile_art_candidates, recent_art_candidates):
            found = [path for path in candidates(profile) if Path(path).is_file()]
            paths = paths or landscape_first(found)
        if paths or name == shown:
            break
    return name, paths


class MainWindow(
    AccountsMixin,
    BannersMixin,
    CleanupMixin,
    ConfirmMixin,
    RunnerDownloadsMixin,
    FoundCopiesMixin,
    OperationsMixin,
    ProbesMixin,
    RemovalMixin,
    SelfUpdateMixin,
    ShortcutsMixin,
    StoreActionsMixin,
    WindowStateMixin,
    PredownloadMixin,
    AutoUpdateMixin,
    TrayMixin,
    QMainWindow,
):
    """Nadare's main window."""

    #: A newer release was found by the background update check.
    update_found = pyqtSignal(object)
    notices_found = pyqtSignal(object)
    #: Unused old runners measured in the background: a list of ``(path, bytes)``.
    runner_download_event = pyqtSignal(object, object)
    #: A signed runner recommendation changed: a list of ``runnerindex.Change``.
    runner_pin_updated = pyqtSignal(object)
    #: Games whose folder the Sandbox will refuse (#1299), found off the GUI thread.
    sandbox_broad_found = pyqtSignal(object)
    flatpak_reach_found = pyqtSignal(object)
    sandbox_trust_found = pyqtSignal(object)
    #: Unused WuWa resource tiers measured in the background: ``(profile, items)``.
    quality_cleanup_ready = pyqtSignal(str, object)
    #: Missing Flatpak packages were installed (or failed): ``(ok, message)``.
    graphics_installed = pyqtSignal(bool, str)
    #: The background Sandbox probe finished (#1207 b191).
    sandbox_ready_known = pyqtSignal(bool)
    #: Games found in another folder at start-up: ``{profile: [Copy, ...]}`` (#1293).
    found_copies_ready = pyqtSignal(object)
    #: The other copies' folders, measured: ``(profile, [Spare], chosen Copy)`` (#1300).
    spare_copies_ready = pyqtSignal(str, object, object)
    #: Spare folders deleted: ``(profile, [(Spare, problem or "")])``.
    spare_copies_done = pyqtSignal(str, object)

    def _startup_timer(self, delay_ms: int, callback: Callable[[], None]) -> None:
        """Schedule a start-up check; conftest replaces this so unit tests start no timer.

        Every delayed check from ``__init__`` goes through here, so a new start-up timer is
        neutral in tests by construction instead of needing its own stub (#1299, #1701, #1728).
        """
        QTimer.singleShot(delay_ms, callback)

    def __init__(
        self, config: Config, profile: str | None = None, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._current_profile = ""
        self._graphics_fix = ""
        self._graphics_refs: tuple[str, ...] = ()
        self._installing_graphics = False
        self._graphics_restart = False
        self._settings_return = ""  # the game page Settings was opened from, if any
        self._runner_update_profile = ""  # the game a critical runner offer opens
        self._operations = OperationPresentation()
        # Compatibility views for the unchanged account/update/removal adapters.
        self._busy = self._operations.busy
        #: Profiles with a live predownload, kept apart from the main busy state: Play stays free.
        self._predownload_running: set[str] = set()
        # First installs the user stopped with "remove": the Remove dialog follows the stop.
        self._remove_after_cancel: set[str] = set()
        self._steam_setup_dialog = None  # the one open Set up window, if any
        self._safety_dialog = None  # the one open Safety check result, if any
        self._safety_task: SafetyCheckTask | None = None
        #: Set while the window is hidden with a game still running: a late safety result
        #: must not pop a window back up. Cleared by showEvent.
        self._safety_hidden = False
        self._safety_signals = SafetyCheckSignals()
        self._safety_signals.finished.connect(self._on_safety_done)
        self._finish_timer = QTimer(self)
        self._finish_timer.setSingleShot(True)
        self._finish_timer.timeout.connect(self._maybe_finish_background_close)
        self._launch_sheet = None
        self._launch_sheet_profile = None
        #: Latest ``(fraction, detail, eta text)`` and the ETA estimator per install (#773).
        self._download_progress: dict[str, tuple[float | None, str, str]] = {}
        self._download_covers: dict[str, tuple[str, ...]] = {}
        self._download_elsewhere: set[str] = set()
        self._reading_downloads = False
        self._offered_updates: set[str] = set()
        self._download_eta: dict[str, EtaEstimator] = {}
        self._init_runner_downloads()
        #: Set when the window was closed while a game ran: Nadare stays alive,
        #: hidden, and quits once the last game exits.
        self._quit_after_games = False
        #: True once the window is really closing: callbacks must not start new work.
        self._closing = False
        self._icons_asked: set[str] = set()  # games whose icon was looked up this session
        self._confirming_close = False
        self._terms_dialog: TermsDialog | None = None
        #: Open Netmarble paste boxes, by profile (Mongil's sign-in).
        self._nm_paste: dict[str, NetmarblePasteDialog] = {}
        #: Terms offers that came in while a terms dialog was open, shown in turn (#799).
        self._terms_waiting: list[tuple[str, str]] = []
        #: A SIGTERM/SIGINT close skips the "still installing" question.
        self._close_requested_by_signal = False
        #: Last rendered state per profile (status/news/media + monotonic stamp).
        self._snapshots: dict[str, dict[str, Any]] = {}
        #: Consecutive failed status probes, used for per-profile retry backoff.
        self._status_errors: dict[str, int] = {}
        #: Failed file checks that stay on the page until a repair or a passing verify.
        self._verify_failures: dict[str, str] = {}
        #: Bumped whenever a profile disappears or reappears, so a result from a
        #: worker started for the old profile cannot land on its same-named
        #: replacement.
        self._generations: dict[str, int] = {}
        #: Generation the last foreground operation had when it started; direct
        #: callers without an operation token fall back to it.
        self._worker_generations: dict[str, int] = {}
        #: Generation each (profile, operation) had when its worker started, so
        #: a stale result cannot hide behind a newer operation of another kind.
        self._operation_generations: dict[tuple[str, str], int] = {}
        self._known_profiles: set[str] = set(config.profiles)
        #: True while the Library grid still needs its first build for this profile set.
        self._library_stale = False
        #: Games found in another folder, and the ones the user said Not now to (#1293).
        self._found_copies: dict[str, list[Any]] = {}
        self._found_copies_ignored: set[str] = set()
        #: A re-pointed game's copies, offered once its status says installed (#1300).
        self._spare_pending: dict[str, tuple[list[Any], Any]] = {}
        #: Runner folders present when the last install/update/launch started, so a
        #: runner it downloaded can be noticed afterwards.
        #: Profiles whose pending ``set_remember`` notice must reach the user.
        self._remember_watching: set[str] = set()
        self._remember_notice: dict[str, str] = {}
        #: Monotonic time each profile last asked for its published version.
        self._update_checked: dict[str, float] = {}
        #: When the last full (game page) check started or answered: only it finds a
        #: predownload, so a library check must not hold it back (#2583).
        self._full_checked: dict[str, float] = {}
        self._full_check_running: set[str] = set()
        self._update_retry: dict[str, tuple[int, float]] = {}
        self._next_version_check = 0.0
        self._checking_play = False
        self._play_updates: dict[str, None] = {}
        #: Profiles whose Remember-me change arrived while a worker owned them.
        self._remember_pending: set[str] = set()
        #: What an earlier, cut-off Uninstall had recorded, while a new one runs.
        self._earlier_removals: dict[str, object] = {}
        #: Backend kinds whose patch index is currently being refreshed in the background.
        self._patch_refreshing: set[str] = set()
        self._patch_refresh_tasks: dict[str, Any] = {}
        #: The third-party tools the open game offers, as the page last read them.
        self._external_tools: tuple = ()
        #: Startup status probes waiting for a free slot, and the ones running (#388 F-07).
        self._probe_queue: deque[str] = deque()
        self._probe_active: dict[str, float] = {}  # profile -> when its probe started
        self._probe_round: Any = None
        self._probe_round_at = 0.0

        # A hand-edited/imported language must never be used to build a path;
        # the resolver only returns a code with a real catalogue, or English.
        language = i18n.resolve_locale(str(config.data.get("language") or ""))
        i18n.set_language(language)
        # Before widgets exist, so Qt's own buttons match the catalogue.
        i18n.install_qt_translations(QApplication.instance(), language)
        apply_theme(self)
        self.setWindowTitle(channel.title(i18n.tr("Nadare")))
        self.setWindowIcon(app_icon())
        self.setMinimumSize(880, 560)  # measured: the game page needs 880 wide
        self._restore_geometry()

        self._build_shell()
        self._show_graphics_banner()

        self.store.install_requested.connect(lambda kind: self._store_install(kind))
        self.store.play_requested.connect(self._store_play)

        self.controller = BackendController(config, self)
        # A predownload may run for an hour; its own controller keeps the main slot free for Play.
        self.predownloads = BackendController(config, self)
        self._wire_controller()
        self.update_found.connect(self._show_update)
        self.notices_found.connect(self._show_notice)
        self.found_copies_ready.connect(self._show_found_copies)
        self.spare_copies_ready.connect(self._offer_spare_copies)
        self.spare_copies_done.connect(self._spare_copies_finished)
        self.graphics_installed.connect(self._graphics_install_finished)
        self.sandbox_ready_known.connect(self._sandbox_probe_answered)
        self._sandbox_probe_running = False
        #: The background probe's answer, used when the cache cannot answer (never re-probed in a
        #: loop; a sandboxed launch refreshes the real cache anyway).
        self._sandbox_ready_answer: bool | None = None
        self.runner_download_event.connect(self._on_runner_download_event)
        self.runner_pin_updated.connect(self._announce_pin_change)
        self.sandbox_broad_found.connect(self._show_sandbox_broad)
        self.flatpak_reach_found.connect(self._show_flatpak_reach)
        self.sandbox_trust_found.connect(self._ask_sandbox_trust)
        self.quality_cleanup_ready.connect(self._offer_quality_cleanup)
        self._start_update_check()
        self._start_notices_check()
        self._start_holds_check()
        self._start_steam_shortcut_cleanup()
        self._start_shortcut_repair()
        # After start-up settles: a bumped runner pin is fetched before the next Play (#1425).
        self._startup_timer(20_000, self._start_runner_prefetch)
        self._schedule_runner_recheck()
        self._startup_timer(2_000, self._renew_covers)
        self._startup_timer(3_000, self._start_sandbox_broad_check)
        self._startup_timer(3_000, self._start_flatpak_reach_check)
        self._startup_timer(3_000, self._start_sandbox_trust_check)
        # Crash leftovers of earlier runs (#1417); after start-up settles.
        self._startup_timer(5_000, self._start_leftover_sweep)
        self._startup_timer(6_000, self._offer_runtime_profile_update)
        # Downloads the last close stopped (user sim P1 #3): asked once, after the first paint.
        self._startup_timer(1_500, self._offer_interrupted_when_shown)

        self._backfill_libraries()
        start_profile = ""
        if profile and profile in self.config.profiles:
            start_profile = profile
        elif self.config.active in self.config.profiles:
            start_profile = self.config.active
        self.refresh_library(update_cards=not start_profile)
        if start_profile:
            self.open_game(start_profile)
        elif not self.config.profiles:
            self.show_store()  # nothing to show in the Library yet: start where games are
        else:
            self.show_library()
        self._probe_all()
        self._start_found_copies_check()

        # Re-check the open game while the window is visible (#371); stopped
        # while hidden by showEvent/hideEvent.
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(STATUS_REFRESH_INTERVAL_MS)
        self._status_timer.timeout.connect(self._on_status_timer)
        self._init_tray()  # #2256
        if self._tray is None:
            self._version_timer = QTimer(self)
            self._version_timer.setInterval(3000)
            self._version_timer.timeout.connect(self._poll_versions)
            self._version_timer.start()

    # ---- window activation -------------------------------------------------
    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._on_window_activated()

    def hideEvent(self, event: Any) -> None:
        self._status_timer.stop()
        super().hideEvent(event)

    def _on_window_activated(self) -> None:
        """Catch up with other processes and re-probe the shown game (#371, #376)."""
        self._sync_profiles_from_disk()
        self._refresh_status_if_idle()

    def _on_status_timer(self) -> None:
        """Re-probe the shown game, backing off while its probes keep failing."""
        if not self.isVisible():
            return
        if self._tray is None:
            self._auto_update_tick()
        if self.stack.currentIndex() == PAGE_DOWNLOADS:
            # Another window or command may start or finish a download (C5).
            self._read_download_files()
            self._refresh_downloads()
            return
        profile = self._current_profile
        if not profile or profile not in self.config.profiles or profile in self._busy:
            return
        if self._status_errors.get(profile, 0):
            checked_at = self._snapshots.get(profile, {}).get("status_at")
            wait = self._status_interval_ms(profile) / 1000
            if checked_at is not None and time.monotonic() - checked_at < wait:
                return
        self._start(profile, "status", silent=True)

    def _status_interval_ms(self, profile: str) -> int:
        """Polling interval: the normal refresh, or an exponential retry after failures."""
        failures = self._status_errors.get(profile, 0)
        if not failures:
            return STATUS_REFRESH_INTERVAL_MS
        return min(60_000 * 2 ** min(failures - 1, 4), STATUS_ERROR_MAX_INTERVAL_MS)

    def _sync_profiles_from_disk(self) -> None:
        """Drop profiles another process removed; keep unsaved local additions."""
        disk = self.config.disk_profile_names()
        if disk is None:
            return  # unreadable file: never read that as "everything was removed"
        dropped: list[str] = []
        for name in list(self.config.profiles):
            if name in disk or name in self.config._removed:
                continue
            if name not in self.config._snapshot:
                continue  # added locally and not saved yet
            with self.config.locked():
                self.config.remove_profile(name)
            # The same rule as removing a game here: no paused download or
            # running probe may survive the name for a later re-add.
            self.controller.forget(name)
            paste = self._nm_paste.get(name)
            if paste is not None:
                paste.reject()  # cancels the login that was waiting for it
            # Already gone from disk: do not let a later save treat it as ours to
            # delete, nor block another process from re-adding the same name.
            self.config._removed.discard(name)
            self.config._snapshot.pop(name, None)
            self._snapshots.pop(name, None)
            self._operations.forget(name)
            self._clear_version_check(name)
            self._update_retry.pop(name, None)
            self._status_errors.pop(name, None)
            self._verify_failures.pop(name, None)
            dropped.append(name)
        if not dropped:
            return
        current_removed = self._current_profile in dropped
        self.refresh_library()
        if current_removed:
            self.show_library()
            self._set_side_status("This game was removed by another Nadare process.")

    def _refresh_status_if_idle(self) -> None:
        """Silently re-probe the shown profile unless a worker owns it (#371)."""
        profile = self._current_profile
        if not profile or profile not in self.config.profiles:
            return
        if profile in self._busy:
            return
        self._start(profile, "status", silent=True)

    # ---- shell -------------------------------------------------------------
    def _build_shell(self) -> None:
        central = QWidget()
        central.setObjectName("Root")
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_sidebar())

        self.ambient = Ambient(self)
        self._ambient_images = ImageLoader(capacity=8, parent=self)
        self._ambient_for: tuple | None = None
        self._ambient_asked = 0
        self.stack = PageStack(self.ambient)
        self.library = LibraryPage(
            ensure_ready=self._ensure_library_cards, waiting=lambda: self._library_stale
        )
        self.game = GameView()
        self.settings = SettingsPage()
        self.store = StoreFlow()
        self.downloads = DownloadsPage()
        self.stack.addWidget(self.library)
        self.stack.addWidget(self.game)
        self.stack.addWidget(self.settings)
        self.stack.addWidget(self.store)
        self.stack.addWidget(self.downloads)
        self.update_banner = InfoBanner()
        self.update_banner.action_clicked.connect(self._on_update_clicked)
        self.update_banner.dismissed.connect(self._dismiss_update)
        right = QWidget()
        right_column = QVBoxLayout(right)
        right_column.setContentsMargins(0, 0, 0, 0)
        right_column.setSpacing(0)
        right_column.addWidget(self.update_banner)
        # "Later" promised a return that a dismissed notice never makes (#2822).
        self.notice_banner = InfoBanner(dismiss_text="Dismiss")
        self.notice_banner.action_clicked.connect(self._open_notice_link)
        self.notice_banner.dismissed.connect(self._dismiss_notice)
        self._notice = None
        right_column.addWidget(self.notice_banner)
        self.play_update_banner = InfoBanner()
        self.play_update_banner.action_clicked.connect(self._cancel_play_update)
        right_column.addWidget(self.play_update_banner)
        self.runner_banner = InfoBanner()
        self.runner_banner.action_clicked.connect(self._review_runner_update)
        self.runner_banner.dismissed.connect(self.runner_banner.hide_banner)
        right_column.addWidget(self.runner_banner)
        self.found_banner = InfoBanner()
        self.found_banner.action_clicked.connect(self._review_found_copies)
        self.found_banner.dismissed.connect(self.found_banner.hide_banner)
        right_column.addWidget(self.found_banner)
        self.graphics_banner = InfoBanner()
        self.graphics_banner.action_clicked.connect(self._on_graphics_action)
        self.graphics_banner.dismissed.connect(self.graphics_banner.hide_banner)
        right_column.addWidget(self.graphics_banner)
        right_column.addWidget(self.stack, 1)
        root.addWidget(right, 1)
        self.toast = Toast(self.stack)
        # On a game page the key art runs on under the rail.
        self._fit_rail()
        self.rail.art = self._paint_rail_art
        self.game.hero.source_changed.connect(self.rail.update)
        self.game.scroll.verticalScrollBar().valueChanged.connect(lambda _value: self.rail.update())
        self.stack.currentChanged.connect(self._on_page_changed)
        self.ambient.changed.connect(self.rail.update)

        # UI intent -> controller / navigation.
        self.library.open_game.connect(self.open_game)
        self.library.play_game.connect(self._library_play)
        self.library.add_game.connect(self.show_store)
        self.game.back_requested.connect(self.show_library)
        self.game.action_requested.connect(self._on_game_action)
        self.game.found_copy_requested.connect(self._use_found_copy)
        self.game.cancel_requested.connect(self._on_cancel)
        self.game.skip_step_requested.connect(self._on_skip_step)
        self.game.pause_requested.connect(self._on_pause)
        self.game.resume_requested.connect(self._on_resume)
        self.game.queue_next_requested.connect(self._on_queue_next)
        self.game.queue_now_requested.connect(self._on_queue_now)
        self.game.remember_toggled.connect(self._on_remember_toggled)
        self.game.sandbox_toggled.connect(self._on_sandbox_toggled)
        self.game.graphics_api_chosen.connect(self._on_graphics_api_chosen)
        self.game.page_option_toggled.connect(self._on_page_option_toggled)
        self.game.settings_requested.connect(self.open_settings)
        self.game.set_console_preference(bool(self.config.data.get("output_expanded", False)))
        self.game.console_preference_changed.connect(self._save_console_preference)
        self.game.remove_requested.connect(self._on_remove_requested)
        self.game.remove_prefix_requested.connect(
            lambda name: self._on_remove_requested(name, preselect=frozenset({"prefix"}))
        )
        self.game.move_requested.connect(self._open_move)
        self.game.shortcut_requested.connect(self._on_shortcut_requested)
        self.game.shortcut_state = shortcut_state
        self.game.desktop_state = on_desktop
        self.library.remove_game.connect(self._on_remove_requested)
        self.library.favourite_toggled.connect(self._on_favourite_toggled)
        self.game.report_requested.connect(self._show_support_report)
        self.game.update_requested.connect(lambda: self._on_update_clicked())
        self.game.steam_setup_requested.connect(self._open_steam_setup)
        self.game.patch_toggled.connect(self._on_patch_toggled)
        self.game.patch_update_requested.connect(self._on_patch_update_requested)
        self.game.language_requested.connect(self._on_language_requested)
        self.game.safety_check_requested.connect(self._run_safety_check)
        self.game.safety_dismissed.connect(self._dismiss_safety)
        self.game.removed_here_requested.connect(self._mark_removed_here)
        self.game.waiting_crash_reported.connect(self._operations.mark_waiting_crash_shown)
        self.settings.saved.connect(self._on_settings_saved)
        self.settings.app_saved.connect(self._on_app_settings_saved)
        self.settings.notice.connect(lambda _profile, text: self._set_side_status(text))
        self.settings.download_requested.connect(self._on_quality_download_requested)
        self.settings.cancelled.connect(self._leave_settings)
        self.settings.remove_requested.connect(self._on_remove_requested)
        self.settings.remake_prefix_requested.connect(self._on_remake_prefix_requested)
        self.settings.report_requested.connect(self._show_support_report)
        self.settings.logs_requested.connect(self._show_logs)
        self.settings.system_check_requested.connect(self._show_system_check)
        self.settings.games_added.connect(lambda _names: self.refresh_library())
        self.settings.games_repaired.connect(self._on_games_repaired)
        self.sidebar_games.play_game.connect(self._library_play)
        self.sidebar_games.remove_game.connect(self._on_remove_requested)
        self.sidebar_games.favourite_toggled.connect(self._on_favourite_toggled)
        self.sidebar_games.open_game.connect(
            lambda name: self._guarded(self._open_from_sidebar, name)
        )

    def _build_sidebar(self) -> QWidget:
        self.rail = Rail()
        side = QVBoxLayout(self.rail)
        side.setContentsMargins(0, scaled(20), 0, scaled(12))
        side.setSpacing(scaled(6))
        middle = Qt.AlignmentFlag.AlignHCenter

        # First public releases are betas: the mark says so, and the version is at the foot.
        about = (
            f"Nadare 雪崩 {__version__}, a beta: expect bugs. "
            "Use Report a problem in a game's More menu to tell us what went wrong."
        )
        self.brand = Brand(about)
        self.brand_mark, self.brand_mark_icon = self.brand.mark, self.brand.icon
        self.wordmark, self.brand_cjk = self.brand.word, self.brand.cjk
        self.beta_pill = self.brand.beta
        self.brand.toggle.clicked.connect(self._toggle_names)
        side.addWidget(self.brand)
        side.addSpacing(scaled(10))
        self.sidebar_games = SidebarGames()
        side.addWidget(self.sidebar_games, 1)
        side.addSpacing(scaled(6))
        self.version_label = QLabel(f"v{__version__}")
        self.version_label.setObjectName("RailVersion")
        self.version_label.setToolTip(about)
        # Shown only when the startup check finds a newer release.
        self.update_button = RailButton("", "update", accent=True)
        self.update_button.setVisible(False)
        self.update_button.clicked.connect(self._on_update_clicked)
        self._update_url = ""
        self._update_version = ""
        #: In-place AppImage update (#771): the release offered, the file installed and waiting
        #: for a restart, the progress dialog, and the worker that does the download.
        self._update_info: Any = None
        self._restart_target: Path | None = None
        self._update_progress: QProgressDialog | None = None
        self._self_update = SelfUpdateFlow(self)
        self._self_update.progress.connect(self._on_update_progress)
        self._self_update.installed.connect(self._on_update_installed)
        self._self_update.failed.connect(self._on_update_failed)
        self._self_update.cancelled.connect(self._on_update_cancelled)
        # The new version is running, so the copy of the old one kept for a bad update can go.
        with contextlib.suppress(Exception):
            running = selfupdate.appimage_target()
            if running is not None:
                # Looking for old links in desktop and Steam shortcuts can take time (#2452).
                threading.Thread(
                    target=selfupdate.cleanup_previous, args=(running,), daemon=True
                ).start()
        self.store_button = RailButton("Store", "store")
        self.store_button.clicked.connect(lambda: self._guarded(self.show_store))
        self.library_button = RailButton("Library", "library")
        self.library_button.clicked.connect(lambda: self._guarded(self.show_library))
        self.downloads_button = RailButton("Downloads", "download")
        self.downloads_button.clicked.connect(lambda: self._guarded(self.show_downloads))
        self.settings_button = RailButton("Settings", "gear")
        self.settings_button.clicked.connect(self._open_settings_from_sidebar)
        for button in (
            self.update_button,
            self.library_button,
            self.store_button,
            self.downloads_button,
            self.settings_button,
        ):
            side.addWidget(button, 0, middle)
        side.addWidget(self.version_label, 0, middle)

        # The newest status, never shown itself: the toast has the messages worth a look.
        self.side_status = QLabel("No game selected", self)
        self.side_status.hide()
        self.side_status.setTextFormat(Qt.TextFormat.PlainText)
        self.side_status.setWordWrap(True)
        self.side_status.setToolTip("No game selected")
        return self.rail

    def _fit_rail(self) -> None:
        """Names or icons alone: as chosen, but a narrow window has no room for names."""
        room = self.width() >= scaled(WIDE_FROM)
        wide = room and bool(self.config.data.get("sidebar_names", False))
        self.brand.toggle.setVisible(room)
        if self.rail.wide != wide:
            buttons = self.rail.findChildren(RailButton)
            for part in (self.rail, self.brand, self.sidebar_games, *buttons):
                part.set_wide(wide)
        self.library.show_brand(not wide)
        if self.game.hero.art_inset != self.rail.width():
            self.game.hero.art_inset = self.rail.width()
            self.game.update()

    def _toggle_names(self) -> None:
        """Kept for the next start; a full disk still leaves it changed for now."""
        with contextlib.suppress(OSError), self.config.locked():
            self.config.data["sidebar_names"] = not self.rail.wide
            self.config.save()
        self._fit_rail()

    def _paint_rail_art(self, painter: QPainter) -> bool:
        if self.stack.currentWidget() is not self.game:
            at = self.rail.mapTo(self, QPoint(0, 0))
            self.ambient.paint(painter, self.size(), at)
            return True
        offset = self.game.mapTo(self.centralWidget(), QPoint(0, 0)).y()
        return self.game.paint_art_beside(painter, self.rail.width(), offset)

    def _light_page(self) -> None:
        """Light the pages with the art of the open game, else of the one played last."""
        if self.stack.currentWidget() is self.game:
            return  # it has its own art, over the whole page
        shown = self._settings_return if self.stack.currentWidget() is self.settings else ""
        art = self.game.hero.source()
        if shown and shown == self._current_profile and art is not None:
            self._ambient_asked += 1  # a lookup still running is out of date
            self._ambient_for = (shown, ())  # exactly what that game's own page shows
            self.ambient.set_art(art)
            return
        profiles = self.config.profiles
        names = sorted(
            profiles, key=lambda each: str(profiles[each].get("last_played") or ""), reverse=True
        )
        if self._current_profile in profiles:
            names.insert(0, self._current_profile)
        if self.stack.currentWidget() is self.library:
            names = []  # its large picture is there already
        games = [(name, dict(profiles[name])) for name in names]
        self._ambient_asked += 1
        asked = self._ambient_asked

        def ready(found: object) -> None:
            if asked == self._ambient_asked and not self._closing:
                self._light_with(*found)

        # The names of the art files are looked up on the disk: not on the GUI thread.
        from .workers import CallTask

        task = CallTask(lambda: _page_art(games, shown), droppable=True)
        task.signals.done.connect(ready)
        QThreadPool.globalInstance().start(task)

    def _light_with(self, name: str, paths: list[str]) -> None:
        """Light the pages with the first of ``paths`` that can be read; none leaves them plain."""
        wanted = (name, tuple(paths))
        if wanted == self._ambient_for:
            return
        self._ambient_for = wanted

        def light(art: QPixmap | None) -> None:
            if self._ambient_for == wanted:
                self.ambient.set_art(art)

        if paths:
            self._ambient_images.request(paths, 1600, 900, light, cover=True)
        else:
            light(None)

    def _on_page_changed(self, _index: int) -> None:
        self._light_page()
        self.rail.update()
        self._sync_notice_banner()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if getattr(self, "toast", None) is not None:  # built after the sidebar and the pages
            self._fit_rail()
        if getattr(self, "toast", None) is not None and self.toast.isVisible():
            self.toast.reposition()

    def _wire_controller(self) -> None:
        self.controller.backend_event.connect(self._on_event)
        self.controller.result.connect(self._on_result)
        self.controller.succeeded.connect(self._on_succeeded)
        self.controller.failed.connect(self._on_failed)
        self.controller.cancelled.connect(self._on_cancelled)
        self.controller.paused.connect(self._on_paused)
        self.controller.busy.connect(self._on_busy)
        self.controller.queued.connect(self._on_queued)
        self.controller.queue_changed.connect(self._refresh_queue_view)
        self.controller.queue_changed.connect(self._refresh_downloads)
        self.controller.busy.connect(lambda *_args: self._refresh_downloads())
        self.controller.paused.connect(lambda *_args: self._refresh_downloads())
        # Cancelling a paused download emits only ``cancelled``: without this its row stayed.
        self.controller.cancelled.connect(lambda *_args: self._refresh_downloads())
        self.downloads.pause_requested.connect(lambda name: self.controller.pause(name))
        self.downloads.resume_requested.connect(self._resume_by_hand)
        self.downloads.cancel_requested.connect(self._cancel_download_row)
        self.downloads.next_requested.connect(lambda name: self.controller.move_to_front(name))
        self.downloads.now_requested.connect(
            lambda name: self.controller.start_now(name, self._can_pause_profile)
        )
        self.downloads.open_requested.connect(self.open_game)
        self.downloads.store_requested.connect(self.show_store)
        self.downloads.predownload_requested.connect(self._predownload_action)
        self.predownloads.paused.connect(self._on_predownload_paused)
        self.downloads.update_requested.connect(self._update_from_downloads)
        self.downloads.update_all_btn.clicked.connect(self._update_all)
        self.game.predownload_requested.connect(self._start_predownload)
        self.game.predownload_cancel_requested.connect(self._cancel_predownload)
        self.predownloads.busy.connect(self._on_predownload_busy)
        self.predownloads.backend_event.connect(self._on_predownload_event)
        self.predownloads.succeeded.connect(self._on_predownload_succeeded)
        self.predownloads.failed.connect(self._on_predownload_failed)
        self.predownloads.cancelled.connect(self._on_predownload_cancelled)

    # ---- navigation chrome -------------------------------------------------
    def _set_active_nav(self, active: str) -> None:
        buttons = (
            ("store", self.store_button),
            ("library", self.library_button),
            ("downloads", self.downloads_button),
            ("settings", self.settings_button),
        )
        for name, button in buttons:
            button.setProperty("active", "true" if name == active else "false")
            repolish(button)

    def _set_side_status(self, text: str) -> None:
        """Say ``text`` for a moment at the top of the page."""
        self._note_status(text)
        if text:
            self.toast.pop(text)

    def _say_error(self, text: str) -> None:
        """Say what went wrong at the top of the page; it stays until it is closed."""
        self._set_side_status(text)
        toast = getattr(self, "toast", None)
        if toast is not None:
            toast.hold()

    def _note_status(self, text: str) -> None:
        """Keep ``text`` as the last status without a message: the page already shows it."""
        self.side_status.setText(text)
        self.side_status.setToolTip(text)

    def show_unexpected_error(self) -> None:
        """An action raised an error nobody caught; the traceback is in the log."""
        self._say_error(i18n.tr("Something went wrong. Use Report a problem to send the details."))

    def _game_title(self, profile: str) -> str:
        """The human title for ``profile`` (falling back to its key)."""
        return profile_title(profile, self.config.profiles.get(profile) or {})

    # ---- profiles / library ------------------------------------------------
    def _profile_generation(self, profile: str) -> int:
        return self._generations.get(profile, 0)

    def _ensure_library_cards(self) -> None:
        """Build the deferred Library grid before something reads or updates its cards."""
        if self._library_stale:
            self._refresh_library_cards()

    def _refresh_library_cards(self) -> None:
        """Build the Library grid now, with the statuses already known."""
        self._library_stale = False
        known = {
            name: snap["status"]
            for name, snap in self._snapshots.items()
            if snap.get("status") is not None and name in self.config.profiles
        }
        self.library.refresh(self.config.profiles, known)
        for name, status in known.items():
            self.library.set_state(name, status)

    def refresh_library(self, *, update_cards: bool = True) -> None:
        """Rebuild the library cards and the sidebar game list from the config."""
        current = set(self.config.profiles)
        for name in self._known_profiles ^ current:
            self._generations[name] = self._profile_generation(name) + 1
            self._operations.forget(name)
            self._automatic.forget(name)
            self._clear_version_check(name)
            if name not in current:
                self.predownloads.forget(name)
                self._clear_predownload_progress(name)
                self.library.forget(name)
                self._snapshots.pop(name, None)  # or a new game of that name shows it
            self._update_retry.pop(name, None)
        # Start-up calls this too. Do not immediately offer a game just removed with files kept.
        if not self._known_profiles - current:
            self.settings.libraries_panel.rescan(self.config)
        self._known_profiles = current
        if update_cards and not self._library_stale:
            self._refresh_library_cards()
        else:
            self._library_stale = True  # built when the Library is opened (#2806)
        self.sidebar_games.set_hide_uninstalled(
            bool(self.config.data.get("sidebar_hide_uninstalled", False))
        )
        self.sidebar_games.set_profiles(self.config.profiles)
        self._fetch_icons()
        self.store.set_installed_kinds(frozenset(steamstore.installed_kinds(self.config.profiles)))

    def _fetch_icons(self) -> None:
        """Get the icons of games that are new here, off the GUI thread."""
        from .workers import CallTask

        games = [dict(profile) for profile in self.config.profiles.values()]
        kinds = {kind for kind in map(storeicons.key, games) if kind}
        if kinds <= self._icons_asked or self._closing:
            return
        self._icons_asked |= kinds

        def ready(changed: object) -> None:
            if changed and not self._closing:
                self.sidebar_games.reload_icons()

        task = CallTask(lambda: storeicons.refresh(games), droppable=True)
        task.signals.done.connect(ready)
        QThreadPool.globalInstance().start(task)

    def _renew_covers(self) -> None:
        """Replace covers the project's list has newer ones for, off the GUI thread."""
        from ..core import artwork
        from .workers import CallTask

        if self._closing:
            return
        games = [dict(profile) for profile in self.config.profiles.values()]

        def ready(changed: object) -> None:
            if self._closing:
                return
            if changed:
                self.library.reload_art()
            self.store.grid.renew_art()

        task = CallTask(
            lambda: artwork.renew_covers(games, stopped=lambda: self._closing), droppable=True
        )
        task.signals.done.connect(ready)
        QThreadPool.globalInstance().start(task)

    def _on_favourite_toggled(self, profile: str, favourite: bool) -> None:
        """Persist a library pin and update both copies of the cover."""
        before = bool((self.config.profiles.get(profile) or {}).get("favourite", False))
        if not self.config.set_favourite(profile, favourite):
            return
        error = ""
        with self.config.locked():
            try:
                self.config.save()
            except OSError as exc:
                self.config.set_favourite(profile, before)  # memory matches the disk
                error = str(exc)
        self.refresh_library()
        if error:
            self._say_error(i18n.tr("Could not save this choice: {error}", error=error))

    def _remember_active(self, name: str) -> None:
        """Reopen this game next start (the config's ``active_profile``)."""
        if self.config.active == name:
            return
        try:
            with self.config.locked():
                self.config.set_active(name)
                self.config.save()
        except OSError:
            pass

    def show_library(self) -> None:
        self._ensure_library_cards()
        self.stack.setCurrentIndex(PAGE_LIBRARY)
        self._current_profile = ""
        self._set_active_nav("library")
        self.sidebar_games.set_active("")
        self._note_status("Library")

    def show_store(self) -> None:
        self.store.show_grid()
        self.stack.setCurrentIndex(PAGE_STORE)
        self._current_profile = ""
        self._set_active_nav("store")
        self.sidebar_games.set_active("")
        self._note_status("Store")
        self.store.grid.focus_search()

    def show_downloads(self) -> None:
        self._read_download_files()
        self._refresh_downloads(force=True)
        self.stack.setCurrentIndex(PAGE_DOWNLOADS)
        self._current_profile = ""
        self._set_active_nav("downloads")
        self.sidebar_games.set_active("")
        self._note_status("Downloads")

    def _read_download_files(self) -> None:
        """Refresh local locks and cover paths off the GUI thread, once per poll."""
        from .workers import CallTask

        if self._reading_downloads or self._closing:
            return
        self._reading_downloads = True
        names = list(self.config.profiles)
        idle = [
            name for name in names if name not in self._busy and not self.predownloads.is_busy(name)
        ]

        def read():
            locks = {name for name in idle if process.operation_in_progress(name)}
            return locks, {name: self._download_art(name) for name in names}

        task = CallTask(read)
        task.signals.done.connect(self._download_files_ready)
        task.signals.failed.connect(self._download_files_ready)
        QThreadPool.globalInstance().start(task)

    def _download_files_ready(self, result: object) -> None:
        self._reading_downloads = False
        if isinstance(result, tuple) and not self._closing:
            self._download_elsewhere, self._download_covers = result
            self._refresh_downloads()

    def _available_updates(self, overview: InstallOverview) -> dict[str, DownloadRow]:
        listed = {name for name, _ in overview.running + overview.waiting + overview.paused}
        updates = {}
        for name in self.config.profiles:
            if name in listed or name in self._download_elsewhere:
                continue
            status = self._snapshots.get(name, {}).get("status")
            if status is None:
                continue
            facts = gamefacts.CommonStatus.from_status(status)
            # An install or update that stopped part-way is still owed: listed with Resume,
            # the game page's RESUME (an "install" that keeps what is on disk) (#2570).
            interrupted = facts.state != "error" and facts.install.state() == "interrupted"
            if not interrupted and not gamefacts.update_available(facts):
                continue
            blocked = ""
            if facts.running or self._busy.get(name) == "launch":
                blocked = i18n.tr("Close the game to update")
            elif facts.extensions.get("launcher_open"):
                blocked = i18n.tr("Close the launcher to update")
            elif name in self._busy or self.predownloads.is_busy(name) or not facts.can_update:
                blocked = i18n.tr("Update unavailable right now")
            versions = " → ".join(filter(None, (facts.version, facts.latest_version)))
            size = "" if interrupted else gamefacts.update_size_line(facts.extensions)
            operation = "update"
            if interrupted and facts.extensions.get("update_interrupted") is not True:
                operation = "install"
            updates[name] = DownloadRow(
                name,
                self._game_title(name),
                operation,
                "interrupted" if interrupted else "available",
                detail=" · ".join(filter(None, (versions, size))),
                blocked=blocked,
                art=self._download_covers.get(name, ()),
            )
        return updates

    def _update_from_downloads(self, name: str) -> None:
        row = self._available_updates(self.controller.install_overview()).get(name)
        if row and not row.blocked:
            self._on_game_action("install" if row.state == "interrupted" else "update", name)

    def _update_all(self) -> None:
        # Interrupted updates are updates; an interrupted first install is not queued by it.
        for name, row in self._available_updates(self.controller.install_overview()).items():
            if row.operation == "update":
                self._update_from_downloads(name)

    def _download_rows(
        self,
        overview: InstallOverview | None = None,
        updates: dict[str, DownloadRow] | None = None,
    ) -> list[DownloadRow]:
        if overview is None:
            overview = self.controller.install_overview()
        if updates is None:
            updates = self._available_updates(overview)
        rows: list[DownloadRow] = []
        for name, operation in overview.running:
            if name not in self.config.profiles:
                continue
            fraction, detail, eta = self._download_progress.get(name, (None, "", ""))
            rows.append(
                DownloadRow(
                    name,
                    self._game_title(name),
                    operation,
                    "running",
                    detail=detail,
                    fraction=fraction,
                    eta=eta,
                    can_pause=operation in PAUSABLE and self._can_pause_profile(name),
                    art=self._download_covers.get(name, ()),
                )
            )
        for index, (name, operation) in enumerate(overview.waiting):
            if name not in self.config.profiles:
                continue
            rows.append(
                DownloadRow(
                    name,
                    self._game_title(name),
                    operation,
                    "waiting",
                    ahead=index,
                    can_pause=operation in PAUSABLE and self._can_pause_profile(name),
                    can_now=self.controller.can_start_now(name, self._can_pause_profile),
                    art=self._download_covers.get(name, ()),
                )
            )
        for name, operation in overview.paused:
            if name in self.config.profiles:
                # Paused here, but another window or command took the game over: Resume
                # would only be refused by the lock (C5, r3b05 F2).
                elsewhere = name in self._download_elsewhere
                if elsewhere:
                    state = "elsewhere"
                elif self.controller.is_offline_paused(name):
                    state = "paused_offline"
                else:
                    state = "paused"
                rows.append(
                    DownloadRow(
                        name,
                        self._game_title(name),
                        operation,
                        state,
                        art=self._download_covers.get(name, ()),
                    )
                )
        listed = {row.profile for row in rows}
        for name in self.config.profiles:
            if name not in listed and name in self._download_elsewhere:
                rows.append(
                    DownloadRow(
                        name,
                        self._game_title(name),
                        "elsewhere",
                        "elsewhere",
                        art=self._download_covers.get(name, ()),
                    )
                )
        # Keep an offered update in its slot through queueing and progress.
        self._offered_updates.intersection_update(
            row.profile for row in rows if row.operation == "update"
        )
        self._offered_updates.update(updates)
        slots = {row.profile: row for row in rows if row.profile in self._offered_updates}
        slots.update(updates)
        rows = [row for row in rows if row.profile not in slots]
        rows.extend(slots[name] for name in self.config.profiles if name in slots)
        rows.extend(self._predownload_rows())
        return self._group_runner_rows(rows)

    def _download_art(self, name: str) -> tuple[str, ...]:
        """The icon files a Downloads row tries, the same as the rail's (#1623)."""
        profile = self.config.profiles.get(name)
        return tuple(icon_candidates(profile)) if isinstance(profile, dict) else ()

    def _refresh_downloads(self, force: bool = False) -> None:
        """Keep the Downloads entry's count current, and the list when the page is open."""
        if self._closing:
            return
        overview = self.controller.install_overview()
        active = len(overview.running) + len(overview.waiting) + self._runner_active_count()
        updates = self._available_updates(overview)
        early = [row.state for row in self._predownload_rows()]
        active += early.count("running")
        paused = len(overview.paused) + early.count("paused")
        text, tip = downloads_label(
            active, paused, len(updates) + early.count("offered"), early.count("failed")
        )
        self.downloads_button.setText(text)
        self.downloads_button.setToolTip(tip)
        if force or self.stack.currentIndex() == PAGE_DOWNLOADS:
            self.downloads.set_rows(self._download_rows(overview, updates))

    def _track_download_progress(self, profile: str, event: Event) -> None:
        """Remember the latest progress of an install for the Downloads page."""
        if event.kind == "step" and not (event.data or {}).get("same_bar"):
            # A new phase may report fractions without its own byte total. A step that goes
            # on with the same bar (the next Sophon package, #2196) keeps them.
            self._reset_download_speed(profile)
            self._download_eta.pop(profile, None)
            self._download_progress.pop(profile, None)
        if event.progress is None and event.kind not in ("step", "progress"):
            self._download_transfer_text(profile, event, None, "")
            return
        fraction, detail, _ = self._download_progress.get(profile, (None, "", ""))
        eta = self._download_eta_text.get(profile, "")
        if event.progress is not None:
            fraction = max(0.0, min(1.0, float(event.progress)))
            estimator = self._download_eta.setdefault(profile, EtaEstimator())
            eta = format_eta(estimator.update(fraction, time.monotonic())) or ""
            self._download_eta_text[profile] = eta
        eta = self._download_transfer_text(profile, event, fraction, eta)
        if event.kind in ("step", "progress") and event.message:
            detail = event.message
        self._download_progress[profile] = (fraction, detail, eta)
        if self.stack.currentIndex() == PAGE_DOWNLOADS:
            self.downloads.update_progress(profile, fraction, detail, eta)

    def open_game(self, profile: str) -> None:
        """Show the per-game page for ``profile``."""
        if profile not in self.config.profiles:
            self.show_library()
            return
        self._current_profile = profile
        self._remember_active(profile)
        snp = self._snapshots.get(profile, {})
        self.game.set_profile(
            profile,
            self.config.profiles[profile],
            GameSnapshot(
                status=snp.get("status"),
                news=snp.get("news"),
                media=snp.get("media"),
                qr=snp.get("qr"),
            ),
        )
        self.game.set_found_copy(self._found_copy_path(profile))
        self.game.set_unfinished_removal(pending.removal_leftovers(self.config.profiles[profile]))
        self.game.set_safety_result(safetycheck.load_result(profile))
        self.game.set_safety_running(
            self._safety_task is not None and self._safety_task.profile == profile
        )
        self._sync_predownload_line(profile)
        self.game.set_account_controls(
            supports_login(str(self.config.profiles[profile].get("backend") or ""))
        )
        self.game.set_remember(
            supports_remember_me(str(self.config.profiles[profile].get("backend") or "")),
            bool(self.config.profiles[profile].get("remember_me", False)),
        )
        self._sync_sandbox(profile)
        self._sync_graphics_api(profile)
        self._sync_page_options(profile)
        self._sync_patch(profile)
        self._sync_external(profile)
        self._start_patch_index_refresh(profile)
        self.stack.setCurrentIndex(PAGE_GAME)
        self._set_active_nav("game")  # the game's own tile is marked
        self.sidebar_games.set_active(profile)
        title = self._game_title(profile)
        snap_status = snp.get("status")
        running = bool(gamefacts.is_running(snap_status))
        self._note_status(f"Playing {title}" if running else f"Viewing {title}")
        self._sync_notice_banner()
        self.rail.update()
        self._operations.sync_paused(profile, self.controller.paused_operation(profile))
        operation_view = self._operations.view(profile)
        if operation_view.busy is not None:
            self.game.set_busy(
                operation_view.busy,
                waiting_crash_shown=operation_view.waiting_crash_shown,
                started_at=operation_view.started_at,
            )
            for past in operation_view.events:
                self.game.append_event(past)
            if operation_view.queued:
                self._show_waiting(profile, operation_view.busy)
            # A live login QR is a one-shot event; restore it from the snapshot
            # so leaving and returning does not lose the code for the rest of
            # the (up to 300 s) auth run.
            self.game.show_qr(snp.get("qr"))
        else:
            # Status always refreshes, but silently (no busy/CANCEL flash).
            self._start(profile, "status", silent=True)
            if operation_view.paused is not None:
                self.game.set_paused(operation_view.paused)

    def _open_from_sidebar(self, profile: str) -> None:
        """Clicking the game whose page is open does nothing: a rebuild makes the picture jump."""
        if self.stack.currentIndex() == PAGE_GAME and self._current_profile == profile:
            return
        self.open_game(profile)

    def _guarded(self, action: Any, *args: Any) -> None:
        """Run a sidebar navigation, first asking when Settings holds unsaved edits (#852)."""
        if self.stack.currentIndex() == PAGE_SETTINGS and not self.settings.confirm_leave():
            return
        action(*args)

    def _open_settings_from_sidebar(self) -> None:
        """The rail opens Nadare's own settings; a game's are behind the gear on its page."""
        if self.stack.currentIndex() == PAGE_SETTINGS:
            if self.settings.app_only() or not self.settings.confirm_leave():
                return
        self.open_settings(app=True)

    def open_settings(self, *, app: bool = False) -> None:
        profile = "" if app else self._current_profile
        self._settings_return = profile
        if profile and profile in self.config.profiles:
            self.settings.load(self.config, profile)
            status = f"Settings · {self._game_title(profile)}"
        else:
            # No game open (Library, Store, Downloads, or no games at all): Nadare's own.
            self.settings.load_app_only(self.config)
            status = "Settings · Nadare"
        self.stack.setCurrentIndex(PAGE_SETTINGS)
        self._set_active_nav("" if profile else "settings")
        self.sidebar_games.set_active(profile)
        self._note_status(status)

    def _open_move(self, profile: str) -> None:
        """Open Settings on the tab where the game can be moved."""
        self.open_settings()
        self.settings.show_move_section()

    def _show_support_report(self, profile: str) -> None:
        from .support_report import ReportDialog, ReportTask

        # Empty profile (app-only Settings) opens an app-level report, not the active game (#2503).
        selected = profile if profile in self.config.profiles else ""
        self._report_dialog = ReportDialog(self, selected)
        self._report_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if hasattr(self._report_dialog, "set_bundle_context"):
            self._report_dialog.set_bundle_context(
                config=self.config.data,
                game_folders=game_log_folders(self.config.profiles),
                config_path=self.config.path,
            )
        self._report_dialog.show()
        task = ReportTask(dict(self.config.data), selected, getattr(self.config, "path", None))
        task.signals.finished.connect(self._report_dialog.set_report)
        QThreadPool.globalInstance().start(task)

    def _patch_spec(self, profile: str):
        from ..core import patchspecs

        data = self.config.profiles.get(profile) or {}
        specs = patchspecs.specs_for(str(data.get("backend") or ""))
        return specs[0] if specs else None

    def _sync_patch(self, profile: str) -> None:
        """Tick the English patch switch when the install holds the patch (#1866)."""
        from ..core import patchops

        spec = self._patch_spec(profile)
        if spec is None or profile != self._current_profile:
            return
        try:
            backend = core_backends.create(profile, self.config)
        except core_backends.BackendError:
            self.game.set_patch(False)
            return
        from ..core import patchspecs

        applied = spec.id in patchops.recorded(backend)
        if applied and patchspecs.paused(spec):
            # Retired (KiboTL): only a copy whose files are still in the game counts; a record a
            # game update made stale goes when the player next picks a language.
            applied = spec.id in patchops.in_place_ids(backend)
        outdated = applied and patchops.is_outdated(backend, spec)
        self.game.set_patch(
            applied,
            outdated=outdated,
            note=patchops.page_note(backend, spec),
            paused=patchspecs.paused(spec),
        )

    def _sync_external(self, profile: str) -> None:
        """Show the Language row (third-party patchers) and what the install holds (#2054)."""
        from ..core import externalops, externalpatch

        if profile != self._current_profile:
            return
        try:
            backend = core_backends.create(profile, self.config)
        except core_backends.BackendError:
            self._external_tools = ()
            self.game.set_external(())
            return
        tools = externalops.offered(backend)
        self._external_tools = tools
        if not tools:
            self.game.set_external(())
            return

        from .workers import CallTask

        snap = self._snapshot(profile)
        disabled = externalpatch.switched_off()
        self._show_external_states(tools, snap.get("external_states", {}), disabled)
        if snap.get("external_reading"):
            snap["external_again"] = True
            return
        snap["external_reading"] = True
        generation = self._profile_generation(profile)

        def read():
            states = {}
            for tool in tools:
                try:
                    states[tool.id] = externalops.status(backend, tool.id)
                except core_backends.BackendError:
                    states[tool.id] = "none"
            return states

        def done(result):
            snap.pop("external_reading", None)
            if self._closing or generation != self._profile_generation(profile):
                return
            if isinstance(result, dict):
                snap["external_states"] = result
            again = snap.pop("external_again", False)
            if profile == self._current_profile:
                if again:
                    self._sync_external(profile)
                elif isinstance(result, dict):
                    self._show_external_states(tools, result, disabled)

        task = CallTask(read)
        task.signals.done.connect(done)
        task.signals.failed.connect(done)
        QThreadPool.globalInstance().start(task)

    def _show_external_states(self, tools, states, disabled) -> None:
        # One tool's edits at a time: the one in place, else one the game undid, else none.
        active, state = "", "none"
        for wanted in (("applied", "partial"), ("undone",)):
            found = next((t.id for t in tools if states.get(t.id) in wanted), "")
            if found:
                active, state = found, states[found]
                break
        self.game.set_external(tools, state, active=active, disabled=disabled)

    def _confirm_external(self, tool, hint: str = "") -> bool:
        """The tool's own notice (its steps, then its risks), before anything is fetched or run.

        The full notice shows the first time per game and tool (and again when the notice
        changes); after that a short confirm names the step, with the full text behind Show
        details. Only an accepted notice is remembered, in the game's profile (#2146).
        """
        from ..core import externalpatch

        data = self.config.profiles.get(self._current_profile or "")
        seen = data is not None and externalpatch.notice_seen(data, tool)
        if seen:
            if tool.headless:
                text = i18n.tr(
                    "Run {tool} again? Its notice is unchanged since you accepted it.",
                    tool=tool.short,
                )
            else:
                text = i18n.tr(
                    "Open {tool} again? Its notice is unchanged since you accepted it.",
                    tool=tool.short,
                )
            text += f"\n\n{hint}" if hint else ""
        else:
            text = tool.notice + (f"\n\n{hint}" if hint else "")
        box = QMessageBox(QMessageBox.Icon.Warning, tool.title, text, parent=self)
        if seen:
            box.setDetailedText(tool.notice)  # Qt adds the Show Details button
        label = i18n.tr("Run it") if tool.headless else i18n.tr("Open {tool}", tool=tool.short)
        go = box.addButton(label, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        accepted = box.clickedButton() is go
        if accepted and data is not None and not seen:
            self._remember_external_notice(data, tool)
        return accepted

    def _remember_external_notice(self, data: dict, tool) -> None:
        """Store the accepted notice; a failed save only means the full notice shows again."""
        from ..core import externalpatch

        key = externalpatch.NOTICE_ACK_KEY
        try:
            with self.config.locked():
                had, previous = key in data, data.get(key)
                data[key] = externalpatch.acknowledge_notice(data, tool)
                try:
                    self.config.save()
                except OSError:
                    if had:
                        data[key] = previous
                    else:
                        data.pop(key, None)
                    raise
        except OSError:
            log.warning("could not remember the accepted %s notice", tool.id, exc_info=True)

    def _confirm_restore(self, tool) -> bool:
        """Ask before undoing a headless tool's patch."""
        text = i18n.tr(
            "Put the original Japanese text back? {tool}'s patcher runs again without a "
            "window to undo its changes.",
            tool=tool.short,
        )
        box = QMessageBox(QMessageBox.Icon.Question, tool.title, text, parent=self)
        go = box.addButton(i18n.tr("Restore Japanese"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is go

    def _confirm_kibotl_removal(self) -> bool:
        """Ask before taking the retired KiboTL overlay out (Japanese chosen)."""
        text = i18n.tr(
            "Remove the old KiboTL English patch? Nadare no longer offers it. The original "
            "Japanese files are put back."
        )
        box = QMessageBox(
            QMessageBox.Icon.Question, i18n.tr("Japanese (original)"), text, parent=self
        )
        go = box.addButton(i18n.tr("Restore Japanese"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is go

    def _on_language_requested(self, profile: str, choice: str) -> None:
        """Apply the Language entry the user picked, after the tool's own notice (#2054)."""
        from ..core import externalpatch

        if profile != self._current_profile or not self._external_tools:
            return
        tools = {tool.id: tool for tool in self._external_tools}
        holder = None
        if self.game._external_state in externalpatch.IN_PLACE:
            holder = tools.get(self.game._external_active)
        kibotl = holder is None and self.game._patch_applied
        if choice == "ja":
            if kibotl:
                if self._confirm_kibotl_removal():
                    from ..core import patchspecs

                    self._start(profile, "remove_patch", patchspecs.KIBOTL_EN.id)
                return
            if holder is None:
                undone = tools.get(self.game._external_active)
                if self.game._external_state == "undone" and undone is not None:
                    # Japanese is back already: "Keep Japanese" only drops the old record.
                    self._start(profile, "restore_external_tool", undone.id)
                return
            if holder.headless:
                if self._confirm_restore(holder):
                    self._start(profile, "restore_external_tool", holder.id)
                return
            hint = i18n.tr("In {tool}'s window, choose Restore Japanese.", tool=holder.short)
            if self._confirm_external(holder, hint):
                self._start(profile, "run_external_tool", holder.id)
            return
        tool_id, _, language = choice.partition(":")
        tool = tools.get(tool_id)
        if tool is None:
            return
        entry = next(
            (
                t
                for t in externalpatch.TRANSLATIONS
                if t.tool_id == tool.id and t.language == language
            ),
            None,
        )
        hints = []
        if kibotl:
            hints.append(i18n.tr("Nadare first removes the old KiboTL English patch."))
        if holder is not None and holder.id != tool.id and not holder.headless:
            hints.append(  # one press: its own window opens for the undo
                i18n.tr(
                    "Nadare first opens {other}: choose Restore Japanese there and close it. "
                    "Nadare then puts in the English from {tool}.",
                    other=holder.short,
                    tool=tool.short,
                )
            )
        elif holder is not None and holder.id != tool.id:
            hints.append(
                i18n.tr(
                    "Nadare first puts the Japanese text back from {other}.", other=holder.short
                )
            )
        if not tool.headless and entry is not None and entry.more_languages:
            hints.append(
                i18n.tr(
                    "In {tool}'s window, choose {language} or another language, then apply it.",
                    tool=tool.short,
                    language=language,
                )
            )
        elif not tool.headless:
            hints.append(
                i18n.tr(
                    "In {tool}'s window, choose {language}, then apply it.",
                    tool=tool.short,
                    language=language,
                )
            )
        if entry is not None and entry.more_languages:
            hints.append(i18n.tr(externalpatch.COMMUNITY_NOTE))  # i18n: dynamic
        if self._confirm_external(tool, " ".join(hints)):
            self._start(profile, "run_external_tool", tool.id)

    def _start_patch_index_refresh(self, profile: str) -> None:
        """Refresh patch index pins once off the GUI thread when opening a patched game."""
        from ..core import patchspecs
        from .workers import CallTask

        if self._closing:
            return
        data = self.config.profiles.get(profile) or {}
        kind = str(data.get("backend") or "")
        if not kind or not patchspecs.SPECS.get(kind) or kind in self._patch_refreshing:
            return
        self._patch_refreshing.add(kind)
        task = CallTask(lambda k=kind: patchspecs.refresh(k))
        self._patch_refresh_tasks[kind] = task
        task.signals.done.connect(lambda _specs, k=kind: self._on_patch_index_refreshed(k))
        task.signals.failed.connect(lambda _err, k=kind: self._on_patch_index_refreshed(k))
        QThreadPool.globalInstance().start(task)

    def _on_patch_index_refreshed(self, kind: str) -> None:
        self._patch_refreshing.discard(kind)
        self._patch_refresh_tasks.pop(kind, None)
        current = self._current_profile
        if self._closing or not current:
            return
        data = self.config.profiles.get(current) or {}
        if str(data.get("backend") or "") != kind:
            return
        self._sync_patch(current)

    def _confirm_patch(self, spec) -> bool:
        from . import patch_choice

        choice = patch_choice.offer(spec)
        box = QMessageBox(QMessageBox.Icon.Question, choice.title, choice.text, parent=self)
        go = box.addButton(choice.button, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is go

    def _on_patch_toggled(self, profile: str, on: bool) -> None:
        """The English patch switch: on asks about the risk, then applies; off removes."""
        spec = self._patch_spec(profile)
        if spec is None:
            return
        if on and not self._confirm_patch(spec):
            self._sync_patch(profile)  # said no: the switch shows the files again
            return
        self._start(profile, "apply_patch" if on else "remove_patch", spec.id)

    def _on_patch_update_requested(self, profile: str) -> None:
        """Update an applied English patch to the newer pinned upload."""
        spec = self._patch_spec(profile)
        if spec is None:
            return
        self._start(profile, "update_patch", spec.id)

    def _open_steam_setup(self) -> None:
        """Open the Set up checklist for the Steam game on the open page."""
        profile = self.config.profiles.get(self._current_profile) or {}
        app_id = steam_wiring.steam_app_id(profile)
        if not app_id:
            return
        existing = self._steam_setup_dialog
        if existing is not None:
            # One Set up window at a time: two could change the same files at once.
            try:
                if existing.isVisible():
                    if getattr(existing, "app_id", "") == app_id:
                        existing.raise_()
                        existing.activateWindow()
                        existing.refresh()  # the game may have been installed meanwhile
                        return
                    if steam_setup.steps_running():
                        self._tell_steam_problem(
                            "Another Set up step is still running. Wait for it to finish, "
                            "then open Set up for this game."
                        )
                        return
                    existing.close()  # an idle checklist for another game makes way
            except RuntimeError:  # already deleted
                pass
            self._steam_setup_dialog = None
        try:
            dialog = steam_wiring.build_dialog(
                self,
                app_id,
                binary=str(steam_wiring.profile_value(profile, "steam_binary")),
                runner_events=self.runner_download_event.emit,
            )
        except steam_wiring.SteamUnavailable as exc:
            self._tell_steam_problem(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - never leave the click without an answer
            log.debug("could not open Steam Set up", exc_info=True)
            self._tell_steam_problem(f"Set up could not start: {exc}")
            return
        self._steam_setup_dialog = dialog
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def _ask_steam_step_close(self) -> bool:
        answer = QMessageBox.warning(
            self,
            "Steam Set up is working",
            "A Steam Set up step is still running.\n\nClosing now can leave Steam closed or a "
            "game's files half changed. Close anyway?",
            QMessageBox.StandardButton.Close | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Close

    def _tell_steam_problem(self, text: str) -> None:
        QMessageBox.information(self, "Set up", text)

    def _show_system_check(self) -> None:
        from .system_check import SystemCheckDialog

        self._system_check_dialog = SystemCheckDialog(self, dict(self.config.data))
        self._system_check_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._system_check_dialog.show()
        self._system_check_dialog.run_check()

    def _run_safety_check(self, profile: str) -> None:
        """Run one manual check off the GUI thread; the result is stored per profile."""
        if self._closing or profile not in self.config.profiles:
            return
        if self._safety_task is not None:
            self._safety_task.cancel()
        self.game.set_safety_running(True)
        task = SafetyCheckTask(profile, dict(self.config.profiles[profile]), self._safety_signals)
        self._safety_task = task
        QThreadPool.globalInstance().start(task)

    def _cancel_safety_task(self) -> None:
        """Stop the manual safety check; a late result must not touch a closed window."""
        if self._safety_task is not None:
            self._safety_task.cancel()

    def _on_safety_done(
        self, profile: str, result: safetycheck.SafetyResult, generation=None
    ) -> None:
        if self._safety_task is None or generation is not getattr(
            self._safety_task, "generation", None
        ):
            return
        if generation is None:
            return
        self._safety_task = None
        if result.level != safetycheck.CANCELLED:
            try:
                safetycheck.save_result(profile, result)
                result = safetycheck.load_result(profile) or result
            except OSError:
                log.debug("could not save safety result", exc_info=True)
        # Closing, or hiding with a game still running, ends this window's UI: the result is
        # saved above, but no banner or dialog may bring the window back.
        if self._closing or self._safety_hidden:
            return
        if profile != self._current_profile:
            return
        self.game.set_safety_running(False)
        self.game.set_safety_result(result)
        if result.level == safetycheck.CANCELLED:
            return
        if self._safety_dialog is not None:
            with contextlib.suppress(RuntimeError):
                self._safety_dialog.close()
        self._safety_dialog = SafetyResultDialog(self, result, self._game_title(profile))
        self._safety_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._safety_dialog.show()

    def _dismiss_safety(self, profile: str) -> None:
        """Keep the result but stop showing its banner on this game's page."""
        try:
            safetycheck.dismiss(profile)
        except OSError:
            log.debug("could not remember the dismissed safety banner", exc_info=True)

    def _mark_removed_here(self, profile: str, path: str) -> None:
        """The user removed this empty game folder: stop reading it as a lost drive (#2368)."""
        data = self.config.profiles.get(profile)
        if isinstance(data, dict) and path:
            try:
                with self.config.locked():
                    storage.mark_removed_here(data, path)
                    self.config.save()
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    i18n.tr("Game folder"),
                    i18n.tr("Could not save config: {error}", error=exc),
                )
        self._start(profile, "status", silent=True)

    def _show_logs(self, profile: str) -> None:
        from .logs_dialog import LogsDialog

        # Empty profile (app-only Settings) opens the all-games Logs dialog (#2503).
        selected: str | None = profile if profile in self.config.profiles else None
        self._logs_dialog = LogsDialog(
            list(self.config.profiles),
            profile=selected,
            parent=self,
            game_folders=game_log_folders(self.config.profiles),
        )
        self._logs_dialog.report_requested.connect(self._show_support_report)
        self._logs_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._logs_dialog.show()

    def check_interrupted_runs(self) -> list[runlog.InterruptedRun]:
        """Show a one-time notice when a game's previous run ended unexpectedly (#2511)."""
        found = runlog.unseen_interrupted_runs(list(self.config.profiles))
        if not found:
            return []
        runlog.mark_interrupted_seen(found)
        first = found[0]
        prof = self.config.profiles.get(first.profile)
        title = (prof.get("title") if isinstance(prof, dict) else None) or first.profile
        if len(found) == 1:
            body = i18n.tr(
                "The previous {operation} for {game} ended unexpectedly.",
                operation=first.operation,
                game=title,
            )
        else:
            body = i18n.tr(
                "The previous run for {game} and {more} other game(s) ended unexpectedly.",
                game=title,
                more=len(found) - 1,
            )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(i18n.tr("Previous run interrupted"))
        box.setText(body)
        open_btn = box.addButton(i18n.tr("Open logs"), QMessageBox.ButtonRole.ActionRole)
        report_btn = box.addButton(i18n.tr("Report a problem"), QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        clicked = box.clickedButton()
        if clicked is open_btn:
            self._show_logs(first.profile)
        elif clicked is report_btn:
            self._show_support_report(first.profile)
        return found

    @staticmethod
    def _removal_changed_nothing(result: object) -> bool:
        """True when Remove was refused before it deleted or forgot anything.

        Only removal itself knows (round 5: a tree that lost most of its files but still
        exists is not in ``trees_removed``), so this is its explicit ``refused`` mark.
        """
        return bool(getattr(result, "refused", False))

    def _restore_paused_page(self, profile: str) -> None:
        """After a Remove that changed nothing, show the paused download's RESUME again."""
        if profile == self._current_profile and self.controller.is_paused(profile):
            self.game.set_paused(self.controller.paused_operation(profile))

    def _on_app_settings_saved(self) -> None:
        self._refresh_tray_icon()
        self.refresh_library()

    def _on_settings_saved(self, profile: str) -> None:
        self._sync_remember(profile)
        self._refresh_tray_icon()
        self.refresh_library()
        snap = self._snapshots.get(profile, {})
        for key in ("media", "media_at"):  # the background may have been changed
            snap.pop(key, None)
        self._leave_settings()

    def _on_quality_download_requested(self, profile: str) -> None:
        """Settings > "Download now" after a WuWa quality switch: the normal Update (#1335)."""
        if profile not in self.config.profiles:
            return
        if self.predownloads.is_busy(profile):
            self._show_predownload_error(
                profile, "Wait for the predownload to finish, or stop it first."
            )
            return
        if not self._confirm_action(profile, "update"):
            return
        self._start(profile, "update")

    def _leave_settings(self) -> None:
        """Go back to the game page Settings was opened from; the Library otherwise."""
        origin, self._settings_return = self._settings_return, ""
        # A game removed elsewhere while its Settings were open goes, not reopens (r3b05 F1).
        self._sync_profiles_from_disk()
        if origin and origin in self.config.profiles:
            self.open_game(origin)
        else:
            self.show_library()

    def _sandbox_probe_answered(self, answer: bool) -> None:
        self._sandbox_ready_answer = answer
        self._sandbox_probe_running = False
        self._sync_sandbox(self._current_profile)

    def _probe_sandbox_in_background(self) -> None:
        if self._sandbox_probe_running:
            return
        self._sandbox_probe_running = True

        def run() -> None:
            try:
                answer = bool(gamesandbox.ready())
            except Exception:  # noqa: BLE001 - unknown means not ready
                answer = False
            try:
                self.sandbox_ready_known.emit(answer)
            except RuntimeError:
                self._sandbox_probe_running = False  # the window closed meanwhile

        threading.Thread(target=run, name="nadare-sandbox-probe", daemon=True).start()

    def _backfill_libraries(self) -> None:
        """Give games installed before libraries existed their manifest and library.

        Small and idempotent (one stat per game, a write only when something is missing or
        stale), so it runs before the first Library paint. Never fatal: the games work
        without it, and the next start tries again.
        """
        try:
            with self.config.locked():
                if core_libraries.backfill(self.config):
                    self.config.save()
                # A recovered move into a library keeps its record until the save (#1486).
                from ..core import importmove as core_importmove

                core_importmove.forget_if_recorded(self.config)
        except Exception:  # noqa: BLE001 - start-up must not fail over a manifest
            log.warning("could not bring the game libraries up to date", exc_info=True)
        # Originals a Move could not delete before Nadare closed or crashed (round 2, C4).
        try:
            from ..core import relocate as core_relocate
            from .settings_parts.move import remove_original_quietly

            for name, old, new in core_relocate.pending_originals(self.config):
                remove_original_quietly(self.config, name, old, new, recheck=True)
        except Exception:  # noqa: BLE001 - never fatal at start
            log.warning("could not finish an earlier move", exc_info=True)

    def _library_choices(self, kind: str | None = None) -> list[tuple[str, str]]:
        """The install dialog's Library picker: (label, folder), Linux drives first.

        A library that holds game files only (NTFS, exFAT) is offered only for a ``kind`` that
        can keep its game files apart from the Wine prefix; the install then splits (#2544).
        """
        from ..core import pairedstorage
        from ..core.catalogspecs import PREFIX_ONLY_KINDS

        default = core_libraries.default_root()
        splits = (
            kind is not None
            and kind not in PREFIX_ONLY_KINDS
            and pairedstorage.is_split_eligible(kind)
        )

        # Keep unplugged folders out of Install so it cannot write to the disk underneath.
        return [
            ("Default library", "")
            if root == default
            else (core_libraries.display_path(root), str(root))
            for root, windows in core_libraries.install_libraries(self.config)
            if root == default or (root.is_dir() and (splits or not windows))
        ]

    # ---- backend control ---------------------------------------------------
    def _start(
        self, profile: str, operation: str, payload: object = None, *, silent: bool = False
    ) -> bool:
        """Start ``operation``; ``silent`` marks a background refresh."""
        if self._auto_exiting():
            return False
        # Another process may have removed profiles since the last check (#376).
        self._sync_profiles_from_disk()
        if profile not in self.config.profiles:
            return False
        # A removal runs outside the controller, which would start the new job beside it.
        removing = self._busy.get(profile) == "remove"
        if removing or not self.controller.start(profile, operation, payload):
            if not silent:
                QMessageBox.information(
                    self,
                    "Busy",
                    f"{self._game_title(profile)} is busy. Wait for it to finish, then try again.",
                )
            return False
        generation = self._profile_generation(profile)
        self._operation_generations[(profile, operation)] = generation
        if operation not in SILENT_OPERATIONS:
            self._worker_generations[profile] = generation
        if operation == "launch":
            # The game gets the line and the disk: automatic updates wait for it (#2375).
            self._auto_update_pause_for_play(profile)
            if self.isVisible():
                self._show_launch_sheet(profile)
        return True

    def _snapshot(self, profile: str) -> dict[str, Any]:
        return self._snapshots.setdefault(profile, {})

    @staticmethod
    def _stale(stamp: Any, now: float) -> bool:
        return stamp is None or (now - float(stamp)) > SNAPSHOT_TTL

    def _after_status(self, profile: str) -> None:
        """Refresh news/media only for the game being shown, and only when stale."""
        if self._maybe_auto_update(profile):
            return  # the update owns the profile now; news and checks come after it (#2375)
        if profile != self._current_profile:
            # Probing every profile at startup must not start a news storm; the
            # feed is fetched when the user actually opens that game.
            return
        now = time.monotonic()
        snap = self._snapshots.get(profile, {})
        # Direct-mode games publish a version manifest; refreshing it here keeps
        # status() offline and gives the UPDATE badge a cached value to compare.
        self._maybe_start_check_update(profile)
        if self._stale(snap.get("news_at"), now) and self._start_news(profile):
            return
        self._maybe_start_media(profile)

    def _maybe_start_check_update(self, profile: str) -> bool:
        """Wall time includes suspend and matches the published cache's timestamps."""
        now = time.time()
        # Opted-in games still need the predownload discovery done by the full check.
        full = profile == self._current_profile or autoupdate.enabled(
            self.config.profiles.get(profile, {})
        )
        if (
            not self._version_due(profile, now, full=full)
            or self._auto_exiting()
            or self._auto_playing()
            or self._checking_play
            or self.controller.is_busy(profile)
            or self.controller.paused_operation(profile)
            or self.predownloads.is_busy(profile)
        ):
            return False
        mode = "game_page" if full else "library"
        if not self._start(profile, "check_update", payload=mode, silent=True):
            return False
        self._update_checked[profile] = now
        if full:
            self._full_checked[profile] = now
            self._full_check_running.add(profile)
        else:
            # A previous worker may have ended without delivering its result (#2583).
            self._full_check_running.discard(profile)
        self._next_version_check = now + 2
        return True

    def _version_due(self, profile: str, now: float, full: bool = False) -> bool:
        """Whether a check is due; ``full`` asks for the page check, which a library check
        does not satisfy (#2583). A full check satisfies both."""
        status = self._snapshots.get(profile, {}).get("status")
        if status and (status.data or {}).get("steam_managed"):
            return False
        last = (self._full_checked if full else self._update_checked).get(profile)
        return bool(
            self.config.data.get("check_updates", True)
            and (last is None or not 0 <= now - last < PAGE_UPDATE_CHECK_INTERVAL)
            # A wait longer than the longest one means the clock was set back.
            and not 0 < self._update_retry.get(profile, (0, 0))[1] - now
            <= PAGE_UPDATE_CHECK_INTERVAL
            and self._has_direct_manifest(profile)
        )

    def _clear_version_check(self, profile: str) -> None:
        self._update_checked.pop(profile, None)
        self._full_checked.pop(profile, None)
        self._full_check_running.discard(profile)

    def _version_failed(self, profile: str) -> None:
        self._clear_version_check(profile)
        attempts = min(6, self._update_retry.get(profile, (0, 0))[0] + 1)
        delay = min(PAGE_UPDATE_CHECK_INTERVAL, 30 * 2 ** (attempts - 1))
        self._update_retry[profile] = (attempts, time.time() + delay)

    def _has_direct_manifest(self, profile: str) -> bool:
        """Whether this profile's game has a background update check."""
        data = self.config.profiles.get(profile) or {}
        kind = str(data.get("backend") or "")
        if kind in ("stellasora-yostar", "stove-czn") or kind in DIRECT_KINDS:
            return True  # always direct-download
        if kind == "launcher-nikke":
            # Without its launcher Nadare keeps NIKKE's client current itself.
            extra = data.get("extra")
            nested = extra.get("launcherless") if isinstance(extra, dict) else None
            return data.get("launcherless", nested) is True
        if kind not in ("arknights-yostar", "hbr-yostar", "azurpromilia-jp-yostar"):
            return False
        from ..core import yostar

        return bool(yostar.configured_manifest(data))

    def _maybe_start_media(self, profile: str) -> None:
        if profile != self._current_profile:
            return
        now = time.monotonic()
        snap = self._snapshots.get(profile, {})
        if self._stale(snap.get("media_at"), now):
            self._start_media(profile)

    def _start_news(self, profile: str) -> bool:
        """Kick off the news fetch for profiles whose backend has a source."""
        data = self.config.profiles.get(profile)
        if not data or not supports_news(str(data.get("backend") or "")):
            return False
        return self._start(profile, "news", silent=True)

    def _start_media(self, profile: str) -> bool:
        """Kick off the game-page art: the publisher feed where there is one, a hero otherwise."""
        data = self.config.profiles.get(profile)
        if not data:
            return False
        if not data.get("custom_background") and not supports_hero(str(data.get("backend") or "")):
            return False
        return self._start(profile, "media", silent=True)

    def _download_only_reason(self, info: Any) -> tuple[str, str]:
        """Why the banner can only offer Download, and what to do about it (#1247)."""
        from ..core import selfupdate

        try:
            if selfupdate.asset_urls(info) is None:
                code = selfupdate.NO_ASSET
            else:
                code = selfupdate.why_not_replaceable()
            raw = os.environ.get("APPIMAGE")
            return selfupdate.download_only_reason(code, Path(raw) if raw else None)
        except Exception:  # noqa: BLE001 - only the explanation is lost, never the banner
            log.debug("could not work out why the update is download-only", exc_info=True)
            return "", ""

    def _set_update_tip(self, detail: str) -> None:
        self.update_banner.message_label.setToolTip(detail)
        self.update_banner.action_button.setToolTip(detail)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # Brought back (second start, activation): stay open after the game ends.
        self._quit_after_games = False
        self._safety_hidden = False
        self._close_requested_by_signal = False
        self._tray_quitting = False
        if not self._closing:
            self.controller.reopen()
            self.predownloads.reopen()
        QApplication.setQuitOnLastWindowClosed(True)
        self._status_timer.start()
        self._poll_versions()
        self._start_notices_check()
        super().showEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._keeps_in_tray():
            # Only the window goes; downloads, checks and games carry on (#2256).
            event.ignore()
            self._save_geometry()
            self._hide_to_tray()
            return
        self._confirming_close = True
        try:
            if not self._close_requested_by_signal and not self._confirm_close():
                event.ignore()
                return
        finally:
            self._confirming_close = False
        self._save_geometry()
        self._remember_interrupted_downloads()
        self._close_all_nm_paste()  # shutdown cancels the logins they were waiting for
        if self.controller.launching_profiles():
            # Never kill a running game by closing the launcher: drop the window
            # and everything else, and quit when the game exits.
            self._cancel_safety_task()
            self._safety_hidden = True
            self.controller.shutdown(keep_launches=True)
            self.predownloads.shutdown(keep_launches=True)
            self._quit_after_games = True
            # A hidden last window would otherwise end the event loop (and the
            # game's worker with it).
            QApplication.setQuitOnLastWindowClosed(False)
            event.ignore()
            self.hide()
            if self._tray is None:  # the tray icon says it otherwise (#2256)
                self._notify_still_running()
            return
        self._closing = True
        self._cancel_safety_task()
        if self._runner_prefetch_cancel is not None:
            self._runner_prefetch_cancel.cancel()
        self.controller.shutdown()
        self.predownloads.shutdown()
        self._drop_tray()
        super().closeEvent(event)
        if not QApplication.quitOnLastWindowClosed():
            # The window was already hidden (tray), so Qt will not end the program for it.
            self._quit_app()

    def _notify_still_running(self) -> None:
        """The window is gone but Nadare is not: say so once (#114, no tray icon)."""
        if self._close_requested_by_signal or not self.config.data.get("notify_when_done", True):
            return
        titles = [self._game_title(p) for p in self.controller.launching_profiles()]
        notify.send(*notify.still_running_text(titles))


#: The real Stop download question; tests stub the method (conftest) and call this one directly.
_REAL_ASK_CANCEL_CHOICE = MainWindow._ask_cancel_choice

__all__ = [
    "MainWindow",
    "PAGE_LIBRARY",
    "PAGE_GAME",
    "PAGE_SETTINGS",
    "PAGE_STORE",
    "PAGE_DOWNLOADS",
    "graphics_banner_text",
    "NOTICE_OPERATIONS",
    "UNOFFICIAL_OPERATIONS",
    "download_folder",
    "_REPLAY_EVENTS",
    "SILENT_OPERATIONS",
    "_unknown_backend_message",
    "_status_error_text",
    "UNCANCELLABLE_OPERATIONS",
    "REPROBE_OPERATIONS",
    "_OPERATION_LABELS",
    "STARTUP_PROBE_LIMIT",
    "PROBE_ROUND_MAX_AGE",
    "STARTUP_PROBE_TIMEOUT",
    "_removal_reason_text",
    "capitalised",
    "_window_minimum",
    "_window_size",
    "DOWNLOAD_CONFIRM_BYTES",
]
