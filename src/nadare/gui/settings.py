# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Settings page: runner picker, game folder, language, update check, background.

All values are persisted through :class:`~nadare.core.config.Config`, never by
hand. Runner enumeration prefers ``core.runners`` and degrades gracefully to a
scan of the Nadare runners directory when that module is unavailable.
"""

from __future__ import annotations

import copy as copy  # noqa: E402, F401
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import Qt, pyqtSignal

# Names that tests and callers reach through this module; the code using them moved to
# settings_parts/ (#1248). Re-exported so ``settings.X`` is the same object.
from PyQt6.QtGui import QDesktopServices as QDesktopServices  # noqa: E402, F401
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core import app_uninstall as app_uninstall  # noqa: E402, F401
from ..core import community as community  # noqa: E402, F401
from ..core import flatpakmove, gamefolders, importmove, sandbox, steamdeck
from ..core import libraries as core_libraries
from ..core import screenshots as core_screenshots
from ..core.backends import Option
from ..core.config import Config
from . import i18n
from .disk_space_panel import DiskSpacePanel
from .libraries_panel import LibrariesPanel
from .library import FlowLayout
from .library_picker import LibraryPicker, resolve_other_folder
from .main_window_parts import tray
from .settings_parts.extras import (
    SYSTEM_WINE,
    ExtrasMixin,
    _is_runner_folder,
    _runner_label,
    discover_runners,
)
from .settings_parts.move import (
    MoveMixin,
    _MoveSignals,
)
from .settings_parts.options import (
    _ENV_TOKEN,
    DEFAULT_INT_RANGE,
    INT_RANGES,
    LEGACY_PROFILE_KEYS,
    PLAYER_ADVANCED,
    OptionsMixin,
    _clear_layout,
    _env_to_text,
    args_env_warning,
)
from .settings_parts.persistence import (
    APP_SUBTITLE,
    PersistenceMixin,
)
from .settings_parts.prefix_tools import (
    PrefixToolsMixin,
)
from .settings_parts.search import (
    SearchMixin,
    SettingsSearchCard,
    SettingsSearchForm,
)
from .settings_parts.shared import (
    _ENV_NAME,
    GAME_SUBTITLE,
    _fill_monitor_combo,
    _text_to_env,
)

if TYPE_CHECKING:
    from ..core import relink as relink_core

#: Native language names for the picker; an unknown code shows as-is.
LANGUAGE_NAMES = {"en": "English"}

#: Help under the Settings "Remember me" tick.
REMEMBER_HINT = (
    "Keeps you logged in on this device, so you do not need to sign in each time. "
    "Off by default; turning it off deletes the saved login when you press Save."
)


#: Plain names of the folder settings, for the "points outside the game folder" note.
_FOLDER_KEY_NAMES = {"install_dir": "Game folder", "prefix": "Wine prefix"}


def screenshot_desktop_note(desktop: str | None = None) -> str:
    """What the screenshot key cannot do on this desktop, or ``""`` when nothing is missing."""
    current = core_screenshots.desktop() if desktop is None else desktop
    if not current:
        return (
            "This desktop has no global shortcuts Nadare can set (for example Steam's Game "
            "Mode), so the key does nothing here. Use the desktop's or Steam's own screenshot "
            "key."
        )
    if current == core_screenshots.X11 and core_screenshots.wayland_session():
        return (
            "On this desktop the key works only while the game runs as an X11 (XWayland) "
            "window, which is Proton's default."
        )
    return ""


def libraries_display(path: Path) -> str:
    return core_libraries.display_path(path)


class SettingsPage(
    ExtrasMixin,
    MoveMixin,
    OptionsMixin,
    PersistenceMixin,
    PrefixToolsMixin,
    SearchMixin,
    QWidget,
):
    """Editable settings for one profile plus the shared language/update options."""

    saved = pyqtSignal(str)  # profile name
    #: A sentence to show after the page closes (the side status): profile, text.
    notice = pyqtSignal(str, str)
    #: A changed WuWa quality whose files the player wants now (#1335).
    download_requested = pyqtSignal(str)  # profile name
    cancelled = pyqtSignal()
    remove_requested = pyqtSignal(str)  # profile name
    remake_prefix_requested = pyqtSignal(str)  # profile name
    report_requested = pyqtSignal(str)
    logs_requested = pyqtSignal(str)
    system_check_requested = pyqtSignal()
    games_added = pyqtSignal(list)  # profile names brought back from a library
    games_repaired = pyqtSignal(list)  # profile names pointed at a folder found elsewhere

    def _sync_speed_editors(self, value):
        for editor in getattr(self, "_speed_editors", ()):
            editor.setValue(value)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        self._config: Config | None = None
        self._profile = ""
        # Every backend option key maps to its editor widget. "install_dir" and
        # "runner" live in the Game files card; the rest are built per backend.
        self._option_widgets: dict[str, QWidget] = {}
        self._option_free: dict[str, QLabel] = {}
        self._option_browse: dict[str, QPushButton] = {}
        self._option_rows: list[tuple[bool, int]] = []
        self._options_form: QFormLayout | None = None
        self._files_form: QFormLayout | None = None
        self._install_dir_row = -1
        self._prefix_lock_note: QLabel | None = None
        self._backup_label: QLabel | None = None
        self._backup_button: QPushButton | None = None
        # The Prefix tools buttons of the current backend (#1944); rebuilt with the options.
        self._prefix_tool_buttons: dict[str, QPushButton] = {}
        # Rebuilt with the options form (the old one is deleted with its page).
        self.relink_button = self._make_relink_button()
        self.move_button = self._make_move_button()
        self.change_location_button = self._make_change_location_button()
        self._moving = False
        self._game_active = False  # installed or running: no Change location
        self._move_running = False
        self._game_idle = False  # known idle only after a successful status probe
        self._prefix_lock_generation = 0
        # Relinks waiting for their "is it running?" answer, by ticket: two games can each have
        # one in flight, and an answer must finish its own plan only (final round).
        self._pending_relink: dict[int, tuple[Config, str, relink_core.Relink, str]] = {}
        self._relink_ticket = 0
        self._probed_prefix = ""  # where Nadare says the prefix is (the page may have none set)
        self._fetch_button: QPushButton | None = None
        self._pending_art: dict[str, str] = {}
        self._loaded_state: dict[str, Any] | None = None
        self._app_only = False
        # Search state, kept apart from the page's own visibility decisions (#1810).
        self._search_cards: list[Any] = []
        self._search_hidden_cards: set[Any] = set()
        self._search_active = False
        self._search_applying = False
        self._search_loading = False
        self._search_titles: list[str] | None = None
        self._search_tab = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(32, 24, 32, 28)
        root.setSpacing(16)

        header = QHBoxLayout()
        self.back = QPushButton("←  Back")
        self.back.setObjectName("GhostButton")
        self.back.clicked.connect(self._request_back)
        header.addWidget(self.back)
        header.addStretch(1)
        root.addLayout(header)

        intro = QVBoxLayout()
        intro.setSpacing(6)
        kicker = QLabel("CONFIGURATION")
        kicker.setObjectName("Section")
        intro.addWidget(kicker)
        self.heading = QLabel("Settings")
        self.heading.setObjectName("Title")
        intro.addWidget(self.heading)
        self.subtitle = QLabel(GAME_SUBTITLE)
        self.subtitle.setObjectName("Subtitle")
        intro.addWidget(self.subtitle)
        root.addLayout(intro)

        self._build_search()
        root.addWidget(self.search)
        root.addWidget(self.search_empty)

        # One tab per area. Each tab scrolls on its own so the cards never clip on short displays.
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)
        general_layout = self._tab_page("General")
        game_layout = self._tab_page("Game")
        launcher_tab_layout = self._tab_page("Nadare (all games)")
        self._app_tab = self.tabs.count() - 1

        # ---- profile --------------------------------------------------------
        profile_card, profile_form = self._section(
            "Game", "Basic identity. The game type is fixed when the game is added."
        )
        self.profile_name = QLineEdit()
        self.profile_name.setReadOnly(True)
        self.title = QLineEdit()
        self.title.setPlaceholderText("name shown in the library")
        # The backend is chosen once, in Add game. Switching it afterwards would
        # point the game's existing prefix and files at the wrong driver.
        self._backend_kind = ""
        profile_form.addRow("Game ID", self.profile_name)
        profile_form.addRow("Game name", self.title)
        general_layout.addWidget(profile_card)

        # ---- account --------------------------------------------------------
        account_card, account_form = self._section(
            "Account", "Whether this device remembers the STOVE login for this game."
        )
        self.remember = QCheckBox("Remember me on this device")
        self.remember_hint = QLabel(REMEMBER_HINT)
        self.remember_hint.setObjectName("Subtitle")
        self.remember_hint.setWordWrap(True)
        account_form.addRow("", self.remember)
        account_form.addRow("", self.remember_hint)
        self.account_card = account_card
        general_layout.addWidget(account_card)

        # ---- game files -----------------------------------------------------
        files_card, files_form = self._section(
            "Game files", "Where the game lives and which compatibility layer runs it."
        )
        self.install_dir = QLineEdit()
        self.install_dir.editingFinished.connect(self._update_free_hints)
        self.runner = QComboBox()
        self.runner.setEditable(True)
        self.runner.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        install_row = self._with_browse(self.install_dir, "dir")
        self._install_dir_browse = install_row.findChildren(QPushButton)[0]
        files_form.addRow("Game folder", install_row)
        self._files_form = files_form
        self._install_dir_row = files_form.rowCount() - 1
        self.install_dir_free = QLabel("")
        self.install_dir_free.setObjectName("Muted")
        files_form.addRow("", self.install_dir_free)
        # Where the game is, the Steam way (#1229): its library, or "Outside your libraries".
        self.place_label = QLabel("")
        self.place_label.setObjectName("Muted")
        self.place_label.setWordWrap(True)
        self.place_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.place_label.setVisible(False)
        self.reset_stray_button = QPushButton("Use the game folder's own paths")
        self.reset_stray_button.setObjectName("GhostButton")
        self.reset_stray_button.setToolTip(
            "Point the settings back at the game's own folder. Nothing on disk is moved or deleted."
        )
        self.reset_stray_button.clicked.connect(self._reset_stray)
        self.reset_stray_button.setVisible(False)
        place_box = QWidget()
        place_layout = QVBoxLayout(place_box)
        place_layout.setContentsMargins(0, 0, 0, 0)
        place_layout.setSpacing(4)
        place_layout.addWidget(self.place_label)
        reset_row = QHBoxLayout()
        self.import_move_button = QPushButton("Move into a library…")
        self.import_move_button.setObjectName("GhostButton")
        self.import_move_button.setToolTip(
            "Move this game's folder and Wine prefix into one of your libraries, where Nadare "
            "manages it like a game it installed."
        )
        self.import_move_button.clicked.connect(self._move_import)
        self.import_move_button.setVisible(False)
        reset_row.addWidget(self.import_move_button)
        reset_row.addWidget(self.reset_stray_button)
        reset_row.addStretch(1)
        place_layout.addLayout(reset_row)
        files_form.addRow("", place_box)
        runner_row = QWidget()
        runner_layout = QHBoxLayout(runner_row)
        runner_layout.setContentsMargins(0, 0, 0, 0)
        runner_layout.addWidget(self.runner, 1)
        manage = QPushButton("Manage runners…")
        manage.setObjectName("GhostButton")
        manage.setToolTip("See the Proton runners Nadare downloaded and delete unused ones.")
        manage.clicked.connect(self._open_runners_dialog)
        runner_layout.addWidget(manage)
        self.manage_runners = manage
        files_form.addRow("Runner", runner_row)
        self._runner_row = files_form.rowCount() - 1
        # A game fixed to one build stays there when the tested pin moves on (#1595).
        self.runner_behind = QLabel("")
        self.runner_behind.setObjectName("Muted")
        self.runner_behind.setWordWrap(True)
        self._set_widget_visible(self.runner_behind, False)
        files_form.addRow("", self.runner_behind)
        self.runner.currentIndexChanged.connect(lambda _index: self._update_runner_behind())
        self.runner.editTextChanged.connect(lambda _text: self._update_runner_behind())
        self.remake_prefix_btn = QPushButton("Rebuild Wine prefix…")
        self.remake_prefix_btn.setObjectName("GhostButton")
        self.remake_prefix_btn.setToolTip(
            "Move the current Wine prefix aside and create a fresh one. Your game "
            "files are kept. The old prefix is not deleted."
        )
        self.remake_prefix_btn.clicked.connect(
            lambda: self.remake_prefix_requested.emit(self._profile)
        )
        files_form.addRow("Wine prefix", self.remake_prefix_btn)
        self._remake_prefix_row = files_form.rowCount() - 1
        open_row = QWidget()
        open_layout = QHBoxLayout(open_row)
        open_layout.setContentsMargins(0, 0, 0, 0)
        self.open_game_button = QPushButton("Open game folder")
        self.open_game_button.setObjectName("GhostButton")
        self.open_game_button.clicked.connect(self._open_game_folder)
        self.open_prefix_button = QPushButton("Open Wine prefix")
        self.open_prefix_button.setObjectName("GhostButton")
        self.open_prefix_button.clicked.connect(self._open_prefix_folder)
        open_layout.addWidget(self.open_game_button)
        open_layout.addWidget(self.open_prefix_button)
        open_layout.addStretch(1)
        files_form.addRow("Open", open_row)
        game_layout.addWidget(files_card)

        # ---- game options ---------------------------------------------------
        options_card, options_form = self._section(
            "Game options",
            "Backend-specific settings. Text fields can be left empty to use the default; "
            "use Restore defaults to reset the rest.",
        )
        self.show_advanced = QCheckBox("Show advanced options")
        self.show_advanced.toggled.connect(self._apply_advanced)
        # An active search must hide the rows this just showed, and keep hiding page-hidden ones.
        self.show_advanced.toggled.connect(self._search_options_toggled)
        options_form.addRow("", self.show_advanced)
        self.options_note = QLabel("")
        self.options_note.setObjectName("Muted")
        self.options_note.setWordWrap(True)
        options_form.addRow("", self.options_note)
        self.restore_defaults = QPushButton("Restore defaults")
        self.restore_defaults.setObjectName("GhostButton")
        self.restore_defaults.setToolTip(
            "Put the options in this section back to their defaults. "
            "Nothing is saved until you press Save changes."
        )
        self._set_widget_visible(self.restore_defaults, False)
        self.restore_defaults.clicked.connect(self._restore_option_defaults)
        options_form.addRow("", self.restore_defaults)
        self._options_host = QWidget()
        self._options_host_layout = QVBoxLayout(self._options_host)
        self._options_host_layout.setContentsMargins(0, 0, 0, 0)
        self._options_host_layout.setSpacing(0)
        options_form.addRow(self._options_host)
        self.options_card = options_card
        game_layout.addWidget(options_card)

        # ---- appearance -----------------------------------------------------
        appearance_card, appearance_form = self._section(
            "Appearance", "Optional key art for this game's library card."
        )
        self.background = QLineEdit()
        self.background.setPlaceholderText("optional image for this game's card")
        appearance_form.addRow(
            "Custom background",
            self._with_browse(self.background, "image", clear=True, fetch=True),
        )
        general_layout.addWidget(appearance_card)

        # ---- screenshots ----------------------------------------------------
        screenshots_card, screenshots_form = self._section(
            "Screenshots",
            "Press the key while this game runs to save a screenshot into the folder. If your "
            "desktop already uses that key (for example Print for its own screenshot tool), "
            "Nadare takes it over while the game runs and gives it back when the game closes.",
        )
        self.screenshot_key = QKeySequenceEdit()
        self.screenshot_key.setMaximumSequenceLength(1)
        self.screenshot_key.setClearButtonEnabled(True)
        self.screenshot_key.setToolTip(
            i18n.tr(
                "Click, then press the key (for example Print or Ctrl+F12). Empty turns it off."
            )
        )
        screenshots_form.addRow("Screenshot key", self.screenshot_key)
        self.screenshot_dir = QLineEdit()
        self.screenshot_dir.setReadOnly(True)
        self.screenshot_dir.setPlaceholderText(i18n.tr("choose where screenshots go"))
        folder_row = QWidget()
        folder_layout = QHBoxLayout(folder_row)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        folder_layout.setSpacing(8)
        folder_layout.addWidget(self.screenshot_dir, 1)
        choose = QPushButton(i18n.tr("Choose…"))
        choose.setObjectName("GhostButton")
        choose.clicked.connect(self._choose_screenshot_dir)
        folder_layout.addWidget(choose)
        clear = QPushButton(i18n.tr("Clear"))
        clear.setObjectName("GhostButton")
        clear.clicked.connect(self.screenshot_dir.clear)
        folder_layout.addWidget(clear)
        screenshots_form.addRow("Folder", folder_row)
        self.screenshot_format = QComboBox()
        self.screenshot_format.addItem(i18n.tr("JPEG (smaller files)"), core_screenshots.JPEG)
        self.screenshot_format.addItem(
            i18n.tr("PNG (lossless, about 6× larger)"), core_screenshots.PNG
        )
        screenshots_form.addRow("Format", self.screenshot_format)
        self.screenshot_note = QLabel(screenshot_desktop_note())
        self.screenshot_note.setObjectName("Muted")
        self.screenshot_note.setWordWrap(True)
        self.screenshot_note.setVisible(bool(self.screenshot_note.text()))
        screenshots_form.addRow("", self.screenshot_note)
        general_layout.addWidget(screenshots_card)

        # ---- launcher -------------------------------------------------------
        launcher_card, launcher_form = self._section(
            "Nadare — all games",
            "These settings belong to Nadare itself and apply to every game in Nadare, "
            "not only this one.",
        )
        self.download_speed_limit = QDoubleSpinBox()
        self.download_speed_limit.setRange(0, 100000)
        self.download_speed_limit.setDecimals(2)
        self.download_speed_limit.valueChanged.connect(self._sync_speed_editors)
        launcher_form.addRow(
            i18n.tr("Download speed limit (MB/s, 0 = none)"), self.download_speed_limit
        )
        self.language = QComboBox()
        for code in i18n.available():
            self.language.addItem(LANGUAGE_NAMES.get(code, code), code)
        self.language_label = QLabel("Language")
        self.check_updates = QCheckBox("Check for launcher and game updates")
        self.check_notices = QCheckBox("Show safety and service notices")
        self.check_notices.setToolTip(
            "Nadare reads a small public notices file at start-up, for example a safety "
            "warning about a game launcher. It sends nothing about you. Leave this on "
            "unless you are offline on purpose."
        )
        self.check_holds = QCheckBox(i18n.tr("Ask before starting a game marked dangerous"))
        self.check_holds.setToolTip(
            i18n.tr(
                "Nadare checks a signed list from the project before a game starts. It only "
                "asks you to confirm a launch; installs, updates and stopping a game keep "
                "working. Leave this on."
            )
        )
        self.inhibit_sleep = QCheckBox("Keep the screen awake while a game runs")
        self.inhibit_sleep.setToolTip(
            "Stops the screen from blanking and the computer from sleeping while you play, "
            "for example with a controller. It ends when the game closes."
        )
        self.notify_when_done = QCheckBox("Tell me when an install or update finishes")
        self.notify_when_done.setToolTip(
            "Shows a desktop notification when an install, update or repair ends while Nadare "
            "is in the background. It needs a desktop that shows notifications."
        )
        self.keep_in_tray = QCheckBox(i18n.tr("Close to the tray instead of quitting"))
        self.tray_icon = QComboBox()
        self.tray_icon.addItem(i18n.tr("Colour"), "colour")
        self.tray_icon.addItem(i18n.tr("Monochrome light"), "light")
        self.tray_icon.addItem(i18n.tr("Monochrome dark"), "dark")
        if tray.tray_available():
            self.keep_in_tray.setToolTip(
                i18n.tr(
                    "Closing the window only hides it; downloads carry on. Click the tray icon "
                    "to bring it back, or use its Quit."
                )
            )
        else:
            self.keep_in_tray.setEnabled(False)
            self.keep_in_tray.setToolTip(i18n.tr("This desktop does not show tray icons."))
            self.tray_icon.setEnabled(False)
            self.tray_icon.setToolTip(i18n.tr("This desktop does not show tray icons."))
        self.hide_uninstalled = QCheckBox("Hide games that are not installed in the sidebar")
        self.steam_deck_mode = QCheckBox(i18n.tr("Steam Deck mode"))
        self.steam_deck_mode.setToolTip(
            i18n.tr(
                "On a Steam Deck, Azur Promilia (JP) uses GE-Proton and native Wayland unless its "
                "own Runner or Display setting says otherwise, so the controller gets the game's "
                "layout and the picture fits the screen. Other games are not changed."
            )
        )
        self.sandbox_steam_runtime = QCheckBox(
            i18n.tr("Run sandboxed games in the Steam Runtime (testing)")
        )
        self.sandbox_steam_runtime.setToolTip(
            i18n.tr(
                "Games that use the Sandbox run Proton inside Valve's Steam Runtime, the same "
                "libraries Steam uses. If it cannot be prepared, the game starts the usual way "
                "and the log says why."
            )
        )
        launcher_form.addRow(self.language_label, self.language)
        launcher_form.addRow("", self.check_updates)
        launcher_form.addRow("", self.check_notices)
        launcher_form.addRow("", self.check_holds)
        launcher_form.addRow("", self.inhibit_sleep)
        launcher_form.addRow("", self.notify_when_done)
        launcher_form.addRow("", self.keep_in_tray)
        launcher_form.addRow(i18n.tr("Tray icon"), self.tray_icon)
        launcher_form.addRow("", self.hide_uninstalled)
        launcher_form.addRow("", self.steam_deck_mode)
        launcher_form.addRow("", self.sandbox_steam_runtime)
        # The setting only acts in the Flatpak Sandbox (#2397); elsewhere it would mislead.
        self.sandbox_steam_runtime.setVisible(sandbox.in_flatpak())
        # Only a Deck sees it: everywhere else it would be clutter.
        self.steam_deck_mode.setVisible(steamdeck.detected())
        self.default_monitor = QComboBox()
        self.default_monitor.setToolTip(
            "The monitor every game opens on, unless a game has its own choice. "
            "Works only with native Wayland. Steam games are not affected."
        )
        _fill_monitor_combo(self.default_monitor)
        launcher_form.addRow("Monitor for all games", self.default_monitor)
        self.default_monitor_hint = QLabel(
            "Applies to all games, not to one installation. A game's own Monitor setting "
            "wins; Steam games are not affected. Works only with native Wayland."
        )
        self.default_monitor_hint.setObjectName("Muted")
        self.default_monitor_hint.setWordWrap(True)
        launcher_form.addRow("", self.default_monitor_hint)
        self.gpu = QComboBox()
        self.gpu.setToolTip(
            i18n.tr(
                "Which graphics card every game uses. Automatic leaves the choice to the driver."
            )
        )
        # Card names run long (Mesa adds the chip): sized to the longest one, the picker
        # pushed this tab past Nadare's minimum window. Each item's tooltip keeps the name.
        self.gpu.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.gpu.setMinimumContentsLength(24)
        launcher_form.addRow(i18n.tr("GPU"), self.gpu)
        # In the body, not the footer: at the minimum window width the footer already clips.
        self.system_check_button = QPushButton("System check")
        self.system_check_button.setObjectName("GhostButton")
        self.system_check_button.setToolTip(
            "Check graphics, Vulkan and runners. Nothing is changed or uploaded."
        )
        self.system_check_button.clicked.connect(self.system_check_requested)
        self.system_check_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        launcher_form.addRow("", self.system_check_button)
        self.discord_button = QPushButton("Join our Discord")
        self.discord_button.setObjectName("GhostButton")
        self.discord_button.setToolTip("Open the Nadare community on Discord in your browser.")
        self.discord_button.clicked.connect(self._open_discord)
        self.discord_button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        launcher_form.addRow("", self.discord_button)
        self.uninstall_nadare_button = QPushButton("Uninstall Nadare…")
        self.uninstall_nadare_button.setObjectName("GhostButton")
        self.uninstall_nadare_button.setToolTip(
            "Remove the application while keeping games and settings."
        )
        self.uninstall_nadare_button.clicked.connect(self._uninstall_nadare)
        self.uninstall_nadare_button.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        launcher_form.addRow("", self.uninstall_nadare_button)
        self.move_to_flatpak_button = QPushButton("Move to the Flatpak…")
        self.move_to_flatpak_button.setObjectName("GhostButton")
        self.move_to_flatpak_button.setToolTip(
            "Move your games and settings into the Nadare Flatpak, once (#1353)."
        )
        self.move_to_flatpak_button.clicked.connect(self._move_to_flatpak)
        self.move_to_flatpak_button.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        launcher_form.addRow("", self.move_to_flatpak_button)
        # Only an AppImage/source build on a host where the Flatpak is installed.
        self._set_widget_visible(self.move_to_flatpak_button, flatpakmove.probably_installed())
        # With a single shipped locale the picker is meaningless: hide the row
        # until a second catalogue makes it actionable.
        multiple_languages = len(i18n.available()) > 1
        self._set_widget_visible(self.language_label, multiple_languages)
        self._set_widget_visible(self.language, multiple_languages)
        launcher_tab_layout.addWidget(launcher_card)

        # ---- libraries (Steam-like; Add/Remove act at once, not on Save) ----------------
        libraries_card, libraries_form = self._section(
            "Libraries",
            "Folders Nadare installs games into. A library may be on another drive and may "
            "hold other files: games go in a Nadare folder inside it. Removing a library "
            "only forgets it; its games and files stay.",
        )
        self.libraries_panel = LibrariesPanel(self)
        self.libraries_panel.games_added.connect(self.games_added)
        self.libraries_panel.games_repaired.connect(self.games_repaired)
        libraries_form.addRow(self.libraries_panel)
        launcher_tab_layout.addWidget(libraries_card)

        # ---- disk space (#1417): unused runners and folders of removed games -----------
        disk_card, disk_form = self._section(
            "Disk space",
            "What Nadare keeps on disk. Nothing here is deleted without asking.",
        )
        self.disk_space_panel = DiskSpacePanel(self)
        self.disk_space_panel.runners_requested.connect(self._open_runners_from_card)
        # A measurement landing only changes text; re-filter so an active search does
        # not keep showing stale results (#1810 follow-up).
        self.disk_space_panel.texts_changed.connect(self._search_reapply_soon)
        disk_form.addRow(self.disk_space_panel)
        launcher_tab_layout.addWidget(disk_card)
        # Measured only when the all-games tab is shown: it walks the runner folders.
        self.tabs.currentChanged.connect(self._tab_shown)
        for layout in (general_layout, game_layout, launcher_tab_layout):
            layout.addStretch(1)
        root.addWidget(self.tabs, 1)

        footer = QHBoxLayout()
        # The three secondary buttons wrap onto a second line when the window is narrow; Save
        # stays whole on the right.
        actions_box = QWidget()
        actions = FlowLayout(actions_box, spacing=8)
        self.remove_button = QPushButton("Uninstall or remove…")
        self.remove_button.setObjectName("GhostButton")
        self.remove_button.setToolTip(
            "Remove this game from Nadare, or uninstall it by also ticking its game files. "
            "Game files are kept by default."
        )
        self.remove_button.clicked.connect(self._request_remove)
        actions.addWidget(self.remove_button)
        self.report_button = QPushButton("Report a problem")
        self.report_button.setObjectName("GhostButton")
        self.report_button.clicked.connect(lambda: self.report_requested.emit(self._profile))
        actions.addWidget(self.report_button)
        self.logs_button = QPushButton("Open logs")
        self.logs_button.setObjectName("GhostButton")
        self.logs_button.clicked.connect(lambda: self.logs_requested.emit(self._profile))
        actions.addWidget(self.logs_button)
        # The note ("Saved in <config path>") gets its own line above the buttons: in the row it
        # squeezed every button below its text at the smallest window (b23-rc4 click-through).
        self.note = QLabel("")
        self.note.setObjectName("Muted")
        self.note.setWordWrap(True)
        self.note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        # The paths are there to be copied into a bug report or a file manager (#1875).
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        footer.addWidget(actions_box, 1)
        save = QPushButton("Save changes")
        save.setObjectName("Primary")
        save.setMinimumHeight(44)
        save.clicked.connect(self.save)
        self.save_button = save
        footer.addWidget(save, 0, Qt.AlignmentFlag.AlignBottom)
        root.addWidget(self.note)
        root.addLayout(footer)
        # Tab from the search box goes to the tabs, then into the rows of the open tab.
        self.setTabOrder(self.search, self.tabs)
        self.setTabOrder(self.tabs.tabBar(), self.profile_name)

    def _tab_page(self, title: str) -> QVBoxLayout:
        """Add a scrolling tab called ``title`` and return the layout its cards go into."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Tab from the tab bar should reach the first setting row, not this viewport.
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        content = QWidget()
        content.setObjectName("SettingsContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 12, 2, 2)
        layout.setSpacing(16)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, title)
        return layout

    def confirm_leave(self) -> bool:
        """True when it is fine to leave: nothing unsaved, or the user agreed to discard it."""
        if not self._has_unsaved_changes():
            return True
        answer = QMessageBox.question(
            self,
            "Discard changes",
            "Discard your changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self._loaded_state = self._form_state()  # discarded: the form no longer counts as edited
        return True

    def _request_back(self) -> None:
        """Leave Settings, asking first when the form has unsaved edits."""
        if self.confirm_leave():
            self.cancelled.emit()

    def _request_remove(self) -> None:
        if self._profile:
            self.remove_requested.emit(self._profile)

    # ---- helpers -----------------------------------------------------------
    def _section(self, title: str, subtitle: str) -> tuple[QFrame, QFormLayout]:
        frame = SettingsSearchCard(self)
        frame.setObjectName("Card")
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(22, 18, 22, 20)
        outer.setSpacing(14)

        head = QVBoxLayout()
        head.setSpacing(4)
        heading = QLabel(title.upper())
        heading.setObjectName("Section")
        head.addWidget(heading)
        hint = QLabel(subtitle)
        hint.setObjectName("Subtitle")
        # A long subtitle must wrap, or it sets the whole tab's minimum width (the Libraries
        # card's pushed its Remove button off-screen at the minimum window width).
        hint.setWordWrap(True)
        head.addWidget(hint)
        outer.addLayout(head)

        form = SettingsSearchForm(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(14)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
        outer.addLayout(form)
        self._search_add_card(frame, heading, hint, form)
        return frame, form

    def _choose_screenshot_dir(self) -> None:
        from .screenshots import choose_folder

        chosen = choose_folder(self.window(), "Folder for screenshots", self.screenshot_dir.text())
        if chosen:
            self.screenshot_dir.setText(chosen)

    def _with_browse(
        self, line_edit: QLineEdit, kind: str, *, clear: bool = False, fetch: bool = False
    ) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(line_edit, 1)
        browse = QPushButton("Browse")
        browse.setObjectName("GhostButton")
        browse.clicked.connect(lambda: self._browse(line_edit, kind))
        layout.addWidget(browse)
        if fetch:
            fetch_button = QPushButton("Fetch art")
            fetch_button.setObjectName("GhostButton")
            fetch_button.clicked.connect(self._fetch_art)
            layout.addWidget(fetch_button)
            self._fetch_button = fetch_button
        if clear:
            clear_button = QPushButton("Clear")
            clear_button.setObjectName("GhostButton")
            clear_button.clicked.connect(line_edit.clear)
            layout.addWidget(clear_button)
        return row

    def _choose_move_library(
        self, config: Config, title: str, start: str, *, offer_split_prefix: bool = False
    ) -> str | None:
        """Pick a library for Move, optionally offering prefix-only split to a Linux drive."""
        if (
            not offer_split_prefix
            or "_choose_library" in self.__dict__
            or type(self)._choose_library is not _DEFAULT_CHOOSE_LIBRARY
        ):
            return self._choose_library(config, title, start)
        from .library_picker import SPLIT_PREFIX_CHOICE

        picker = LibraryPicker(
            config, title, self, include_default=False, offer_split_prefix=True
        )
        try:
            accepted = picker.exec() == QDialog.DialogCode.Accepted
            split_chosen = accepted and picker.split_prefix_chosen()
            chosen = picker.chosen() if accepted else None
        finally:
            picker.deleteLater()
        if not accepted:
            return None
        if split_chosen:
            return SPLIT_PREFIX_CHOICE
        if chosen is not None:
            return str(chosen)
        picked = QFileDialog.getExistingDirectory(self, title, start)
        return picked or None

    def _choose_library(self, config: Config, title: str, start: str) -> str | None:
        """Pick a library from the list, or another folder through the folder dialog.

        Tests replace this method; keep the mapping and checks in the callers.
        """
        picker = LibraryPicker(config, title, self, include_default=False)
        try:
            accepted = picker.exec() == QDialog.DialogCode.Accepted
            chosen = picker.chosen() if accepted else None
        finally:
            picker.deleteLater()
        if not accepted:
            return None
        if chosen is not None:
            return str(chosen)
        # "Another folder…" (and no other accepted row) opens the ordinary folder dialog.
        picked = QFileDialog.getExistingDirectory(self, title, start)
        return picked or None

    def _browse(self, line_edit: QLineEdit, kind: str) -> None:
        start = line_edit.text().strip() or str(Path.home())
        if kind == "dir":
            chosen = QFileDialog.getExistingDirectory(self, "Select folder", start)
        elif kind == "file":
            chosen, _ = QFileDialog.getOpenFileName(
                self, "Select file", start, "All files (*)"
            )
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self,
                "Select background image",
                start,
                "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif);;All files (*)",
            )
        if chosen:
            line_edit.setText(chosen)

    def _with_help(self, option: Option, row_widget: QWidget) -> QWidget:
        """Put the option's help (and any install lock note) under its field."""
        wrapper = QWidget()
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(row_widget)
        hint = QLabel(option.help)
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        if option.key == "prefix":
            self._prefix_lock_note = QLabel(self._LOCKED_NOTE)
            self._prefix_lock_note.setObjectName("Muted")
            self._prefix_lock_note.setWordWrap(True)
            self._prefix_lock_note.setVisible(False)
            layout.addWidget(self._prefix_lock_note)
            self._backup_label = QLabel("")
            self._backup_label.setObjectName("Muted")
            self._backup_label.setWordWrap(True)
            self._backup_label.setVisible(False)
            self._backup_button = QPushButton("Delete old backup")
            self._backup_button.setObjectName("GhostButton")
            self._backup_button.setVisible(False)
            self._backup_button.clicked.connect(self._delete_old_backup)
            backup_row = QHBoxLayout()
            backup_row.addWidget(self._backup_label, 1)
            backup_row.addWidget(self._backup_button)
            layout.addLayout(backup_row)
            row = QHBoxLayout()
            row.addWidget(self.move_button)
            row.addWidget(self.relink_button)
            row.addWidget(self.change_location_button)
            row.addStretch(1)
            layout.addLayout(row)
        return wrapper

    def _make_change_location_button(self) -> QPushButton:
        # Parent to the page so an unplaced button can never become a top-level window (#2288).
        button = QPushButton("Change location…", self)
        button.setAutoDefault(False)
        button.setVisible(False)
        button.clicked.connect(self._change_location)
        return button

    #: Shown under the locked prefix field (the note is reworded while a check is pending/failed).
    _LOCKED_NOTE = (
        "The game is installed, so this location is locked: if it changed here, Nadare "
        "would no longer find the game. Use the Move button below to relocate it, or "
        "'I moved it myself' if you already did."
    )

    def _apply_advanced(self, show: bool) -> None:
        if self._options_form is None:
            return
        for advanced, row in self._option_rows:
            self._options_form.setRowVisible(row, bool(show) or not advanced)

    def _in_folder_model(self) -> bool:
        if self._config is None or not self._profile:
            return False
        data = self._config.profiles.get(self._profile)
        return isinstance(data, dict) and gamefolders.in_model(data)

    def _show_placement(self) -> None:
        """Say where the game is (#1229): its library, or outside them, and any stray path."""
        paired = (
            gamefolders.paired_placement(self._config, self._profile)
            if self._config is not None and self._profile
            else None
        )
        if paired is not None:
            self._set_widget_visible(self.import_move_button, False)
            self._set_widget_visible(self.reset_stray_button, False)
            inst_lib = (
                libraries_display(paired.install_library)
                if paired.install_library is not None
                else i18n.tr("Outside your libraries")
            )
            pref_lib = (
                libraries_display(paired.prefix_library)
                if paired.prefix_library is not None
                else i18n.tr("Outside your libraries")
            )
            self.place_label.setText(
                i18n.tr(
                    "Game files: {install_folder} ({install_lib})\n"
                    "Wine prefix: {prefix_folder} ({prefix_lib})",
                    install_folder=str(paired.install_folder),
                    install_lib=inst_lib,
                    prefix_folder=str(paired.prefix_folder),
                    prefix_lib=pref_lib,
                )
            )
            self._set_widget_visible(self.place_label, True)
            return
        place = (
            gamefolders.placement(self._config, self._profile)
            if self._config is not None and self._profile
            else None
        )
        self._set_widget_visible(self.import_move_button, False)
        if place is None or place.folder is None:
            self._set_widget_visible(self.place_label, False)
            self._set_widget_visible(self.reset_stray_button, False)
            return
        folder = str(place.folder)
        if place.library is not None and place.made_by_nadare:
            text = f"Game folder: {folder}\nIn your library {libraries_display(place.library)}."
        elif place.library is not None:
            text = (
                f"Game folder: {folder}\nIn your library {libraries_display(place.library)}. "
                "You added it as an existing install, so Nadare never deletes this folder."
            )
        elif place.made_by_nadare:
            text = (
                f"Game folder: {folder}\nOutside your libraries (its library is no longer "
                "listed). Add the library again, or use Move to put the game into one."
            )
        else:
            # No "Move into a library" yet: for an import, Move only moves the Wine prefix.
            text = (
                f"Game folder: {folder}\nOutside your libraries: Nadare uses the game where it "
                "is and never deletes this folder."
            )
        resettable = [key for key, value in place.stray.items() if value is None or value]
        if place.stray:
            names = ", ".join(_FOLDER_KEY_NAMES.get(key, key) for key in place.stray)
            text += f"\nThese settings point outside the game folder: {names}."
        self.place_label.setText(text)
        self._set_widget_visible(self.place_label, True)
        self._set_widget_visible(self.reset_stray_button, bool(resettable))
        self._set_widget_visible(self.import_move_button, not place.made_by_nadare)

    def _move_import(self) -> None:
        """Move an import into a library (#1229): pick, check, ask, then run the move."""
        config, name = self._config, self._profile
        if config is None or not name or name not in config.profiles:
            return
        if not self._game_idle or self._moving:
            return
        roots = core_libraries.library_roots(config)
        start = str(roots[1] if len(roots) > 1 else Path.home())
        library = self._choose_library(config, "Move into which library?", start)
        if not library:
            return
        library = str(resolve_other_folder(library))
        from ..core import relink as relink_core

        try:
            move = importmove.plan(config, name, library)
        except relink_core.RelinkError as exc:
            QMessageBox.warning(self, "Move into a library", str(exc))
            return
        sources = "\n".join(f"  {source}" for _, source, _ in move.trees)
        answer = QMessageBox.question(
            self,
            "Move into a library?",
            f"Move\n{sources}\ninto {move.home}?\n\nOn the same disk this is instant. On "
            "another disk Nadare copies and checks the copy, and keeps your original for you "
            "to delete (Nadare did not make these folders).\n\n"
            "Afterwards Nadare manages the game like one it installed: Uninstall can delete it.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._run_move(config, name, move.trees[0][1], move.home, import_move=move)

    def _reset_stray(self) -> None:
        """Point stray folder settings back at the game folder and save (nothing on disk moves)."""
        config, name = self._config, self._profile
        if config is None or not name:
            return
        try:
            with config.locked():
                changed = gamefolders.reset_stray(config, name)
                if changed:
                    config.save()
        except OSError as exc:
            QMessageBox.warning(self, "Settings", f"Could not save the settings: {exc}")
            return
        if changed:
            self.load(config, name)

__all__ = [
    "SettingsPage",
    "discover_runners",
    "SYSTEM_WINE",
    "INT_RANGES",
    "DEFAULT_INT_RANGE",
    "SYSTEM_WINE",
    "_runner_label",
    "discover_runners",
    "_is_runner_folder",
    "_MoveSignals",
    "INT_RANGES",
    "DEFAULT_INT_RANGE",
    "PLAYER_ADVANCED",
    "LEGACY_PROFILE_KEYS",
    "_env_to_text",
    "_ENV_TOKEN",
    "args_env_warning",
    "_clear_layout",
    "APP_SUBTITLE",
    "GAME_SUBTITLE",
    "_ENV_NAME",
    "_fill_monitor_combo",
    "_text_to_env",
]

_DEFAULT_CHOOSE_LIBRARY = SettingsPage._choose_library
