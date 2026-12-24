# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Loading a profile into the form and saving the form back.

Settings edits are persisted through detached Config drafts.
"""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSpinBox,
)

from ...core import artwork as artwork_core
from ...core import flatpakfs, gamefolders, graphicsapi, paths, runlog
from ...core import runners as runners_core
from ...core.backends import kinds, supports_remake_prefix, supports_remember_me
from ...core.config import Config, ProfileRemovedElsewhere, as_bool
from ...core.transfer import speed_limit
from .. import i18n
from ..library import profile_title
from ..main_window_parts import tray
from .options import MultiChoiceEditor
from .shared import (
    GAME_SUBTITLE,
    _fill_gpu_combo,
    _fill_monitor_combo,
    _text_to_env,
)

APP_SUBTITLE = "For Nadare and every game in it. Changes are saved as you make them."

#: How long after the last change Nadare's own settings are written.
APP_SAVE_MS = 400


def _own_cover(data: dict[str, Any]) -> str:
    """The cover the player chose for this game; one that Nadare found is not shown as theirs."""
    from ...core import artwork

    if artwork.art_source(data).get("cover") != artwork.SOURCE_USER:
        return ""
    return str(data.get("cover") or "")


class PersistenceMixin:
    """Mixin for :class:`SettingsPage`; see the module text."""

    def _form_state(self) -> dict[str, Any]:
        """The form's current values, for comparing against the loaded ones."""
        state: dict[str, Any] = {
            "title": self.title.text(),
            "cover": self.cover.text(),
            "background": self.background.text(),
            "remember": self.remember.isChecked(),
            "language": self.language.currentData(),
            "download_speed_limit": self.download_speed_limit.value(),
            "check_updates": self.check_updates.isChecked(),
            "check_notices": self.check_notices.isChecked(),
            "check_holds": self.check_holds.isChecked(),
            "inhibit_sleep": self.inhibit_sleep.isChecked(),
            "notify_when_done": self.notify_when_done.isChecked(),
            "keep_in_tray": self.keep_in_tray.isChecked(),
            "tray_icon": self.tray_icon.currentData(),
            "sandbox_steam_runtime": self.sandbox_steam_runtime.isChecked(),
            "steam_deck_mode": self.steam_deck_mode.isChecked(),
            "hide_uninstalled": self.hide_uninstalled.isChecked(),
            "default_monitor": self.default_monitor.currentData(),
            "gpu": self.gpu.currentData(),
        }
        for key, widget in self._option_widgets.items():
            if key == "runner":
                state[key] = self._runner_value()
            elif isinstance(widget, QPlainTextEdit):
                state[key] = widget.toPlainText()
            elif isinstance(widget, QLineEdit):
                state[key] = widget.text()
            elif isinstance(widget, QCheckBox):
                state[key] = widget.isChecked()
            elif isinstance(widget, QSpinBox):
                state[key] = widget.value()
            elif isinstance(widget, QComboBox):
                state[key] = widget.currentData()
            elif isinstance(widget, MultiChoiceEditor):
                state[key] = tuple(widget.values())
        return state

    def _has_unsaved_changes(self) -> bool:
        return self._loaded_state is not None and self._loaded_state != self._form_state()

    def _follow_saved_folders(self, data: dict[str, Any]) -> None:
        """Show the folders a move or relink just saved; every other edit stays unsaved.

        The game's own folders always show the saved place. Any other path that moved along
        does too, unless the user is editing it: then the typed text stays.
        """
        loaded = self._loaded_state
        if loaded is None:
            return
        editors: dict[str, tuple[QLineEdit, str]] = {
            "cover": (self.cover, _own_cover(data)),
            "background": (self.background, str(data.get("custom_background") or "")),
        }
        for option in self._backend_options(self._backend_kind):
            editor = self._option_widgets.get(option.key)
            if option.kind in ("text", "path_dir", "path_file") and isinstance(editor, QLineEdit):
                editors[option.key] = (editor, str(self._option_value(data, option.key) or ""))
        for key, (editor, saved) in editors.items():
            if key in gamefolders.FOLDER_KEYS or editor.text() == loaded.get(key):
                editor.setText(saved)
                saved = editor.text()
            loaded[key] = saved

    def _reload_after_move(self, config: Config, name: str) -> None:
        """Show ``name`` as saved after its folders changed, without dropping unsaved edits."""
        if not self._has_unsaved_changes() and not self._pending_art:
            self.load(config, name)
            return
        data = config.profile(name)
        self._follow_saved_folders(data)
        self._update_free_hints()
        self._refresh_backup_row(data)
        self._refresh_prefix_lock(
            any(
                option.key == "prefix" and option.label == "Wine prefix"
                for option in self._backend_options(self._backend_kind)
            )
        )
        self._show_placement()
        self._search_reapply_soon()

    # ---- load / save -------------------------------------------------------
    def load(self, config: Config, profile: str) -> None:
        """Populate the form from ``config`` for ``profile``."""
        self._search_begin_load()
        try:
            self._config = config
            self._profile = profile
            self._set_app_only(False)
            self._pending_art = {}
            self.tabs.setCurrentIndex(0)
            data = config.profile(profile)

            self.profile_name.setText(profile)
            self.heading.setText(f"{profile_title(profile, data)} settings")
            self.title.setText(str(data.get("title") or ""))
            kind = str(data.get("backend") or "")
            self._backend_kind = kind
            self._runner_default_applies = not bool(
                runners_core.profile_value(data, "wine_binary")
            )
            self.install_dir.setText(str(data.get("install_dir") or ""))
            self._update_free_hints()
            runner_text = runners_core.profile_runner_value(data)
            if not self._reload_runners(runner_text):
                self.runner.setEditText(runner_text)
            self._update_runner_behind()
            self.cover.setText(_own_cover(data))
            self.background.setText(str(data.get("custom_background") or ""))
            self._load_options(kind, data)
            self._update_free_hints()
            self._refresh_backup_row(data)
            if self._files_form is not None:
                self._files_form.setRowVisible(
                    # Only where the backend can do it: the generic Wine game uses the Proton
                    # default too but has no Rebuild prefix.
                    self._remake_prefix_row, supports_remake_prefix(kind)
                )
            has_wine_prefix = any(
                option.key == "prefix" and option.label == "Wine prefix"
                for option in self._backend_options(kind)
            )
            self._refresh_prefix_lock(has_wine_prefix)
            self._show_placement()

            supported = supports_remember_me(str(data.get("backend") or ""))
            self.account_card.setVisible(supported)
            self.remember.setChecked(bool(data.get("remember_me", False)))

            self._load_app_values(config)
            logs = paths.logs_dir() / runlog.game_id(profile)
            self.note.setText(f"Saved in {config.path}\nLogs in {logs}")
            self.logs_button.setToolTip(f"This game's logs, in {logs}")
            self._loaded_state = self._form_state()
        finally:
            self._search_end_load()  # the query survives a profile switch

    def _load_app_values(self, config: Config) -> None:
        """Fill the controls that belong to Nadare itself, not to one game."""
        self.download_speed_limit.setValue(speed_limit(config.data.get("download_speed_limit")))
        self.libraries_panel.load(config)
        self.disk_space_panel.load(config)
        if self.tabs.currentIndex() == self._app_tab:
            self.disk_space_panel.refresh()
        language = i18n.resolve_locale(config.data.get("language"))
        # Unset follows the desktop; a save that leaves the combo alone keeps it unset.
        self._language_followed = language if config.data.get("language") is None else None
        lang_index = self.language.findData(language)
        self.language.setCurrentIndex(lang_index if lang_index >= 0 else 0)
        self.check_updates.setChecked(bool(config.data.get("check_updates", True)))
        self.check_notices.setChecked(bool(config.data.get("check_notices", True)))
        self.check_holds.setChecked(bool(config.data.get("check_holds", True)))
        self.inhibit_sleep.setChecked(bool(config.data.get("inhibit_sleep", True)))
        self.notify_when_done.setChecked(bool(config.data.get("notify_when_done", True)))
        self.keep_in_tray.setChecked(bool(config.data.get("keep_in_tray", False)))
        tray_choice = tray.tray_icon_choice(config.data.get(tray.TRAY_ICON_KEY))
        tray_index = self.tray_icon.findData(tray_choice)
        self.tray_icon.setCurrentIndex(tray_index if tray_index >= 0 else 0)
        self.sandbox_steam_runtime.setChecked(
            bool(as_bool(config.data.get("sandbox_steam_runtime"), False))
        )
        self.steam_deck_mode.setChecked(bool(as_bool(config.data.get("steam_deck_mode"), True)))
        self.hide_uninstalled.setChecked(bool(config.data.get("sidebar_hide_uninstalled", False)))
        saved_monitor = config.data.get("default_monitor")
        _fill_monitor_combo(self.default_monitor, saved_monitor)
        monitor_index = self.default_monitor.findData(str(saved_monitor or ""))
        self.default_monitor.setCurrentIndex(monitor_index if monitor_index >= 0 else 0)
        _fill_gpu_combo(self.gpu, config.data.get("gpu"))
        gpu_index = self.gpu.findData(str(config.data.get("gpu") or ""))
        self.gpu.setCurrentIndex(gpu_index if gpu_index >= 0 else 0)

    def _set_app_only(self, app_only: bool) -> None:
        self._app_only = app_only
        self.subtitle.setText(APP_SUBTITLE if app_only else GAME_SUBTITLE)
        for index in range(self.tabs.count()):
            self.tabs.setTabVisible(index, not app_only or index == self._app_tab)
        # Keep Open logs and Report a problem reachable without a game (#2503).
        self.remove_button.setVisible(not app_only)
        self.art_notice.setVisible(app_only)
        self.report_button.setVisible(True)
        self.logs_button.setVisible(True)
        # Nadare's own page is a place in the rail, not a step away from a game, and has one tab.
        self.back.setVisible(not app_only)
        self.save_button.setVisible(not app_only)
        self.tabs.tabBar().setVisible(not app_only)
        # Qt sends the tabs' focus to the tab bar. Hidden, it held Tab in the search box.
        policy = Qt.FocusPolicy.NoFocus if app_only else Qt.FocusPolicy.TabFocus
        self.tabs.setFocusPolicy(policy)

    def load_app_only(self, config: Config) -> None:
        """Show only Nadare's own settings, for when no game is open."""
        self._search_begin_load()
        try:
            self._config = config
            self._profile = ""
            self._set_app_only(True)
            self._refused_state = None
            self._pending_art = {}
            self.tabs.setCurrentIndex(self._app_tab)
            self.heading.setText("Settings")
            self._load_app_values(config)
            self.note.setText(f"Saved in {config.path}\nLogs in {paths.logs_dir()}")
            self.logs_button.setToolTip(str(paths.logs_dir()))
            self._loaded_state = self._form_state()
        finally:
            self._search_end_load()

    def _watch_app_controls(self) -> None:
        """Save Nadare's own settings a moment after a change; a game's wait for Save."""
        self._app_save = QTimer(self)
        self._app_save.setSingleShot(True)
        self._app_save.setInterval(APP_SAVE_MS)
        self._app_save.timeout.connect(self._save_app_now)
        #: The values of a save that failed.
        self._refused_state: dict[str, Any] | None = None

        def later(*_args: Any) -> None:
            if self._app_only and not self._search_loading:
                self._app_save.start()

        for switch in (
            self.check_updates,
            self.check_notices,
            self.check_holds,
            self.inhibit_sleep,
            self.notify_when_done,
            self.keep_in_tray,
            self.hide_uninstalled,
            self.steam_deck_mode,
            self.sandbox_steam_runtime,
        ):
            switch.toggled.connect(later)
        for combo in (self.language, self.tray_icon, self.default_monitor, self.gpu):
            combo.currentIndexChanged.connect(later)
        self.download_speed_limit.valueChanged.connect(later)

    def _save_app_now(self) -> None:
        """Write what changed on Nadare's own page, without leaving it."""
        self._app_save.stop()
        if self._app_only and self._config is not None and self._has_unsaved_changes():
            if self._form_state() == self._refused_state:
                return  # said once; do not repeat the message for the same values
            if self._write_app_settings():
                self.app_saved.emit()

    def _save_app_only(self) -> None:
        if self._write_app_settings():
            self.saved.emit("")

    def _write_app_settings(self) -> bool:
        config = self._config
        try:
            with config.edit_settings() as draft:
                self._store_app_settings(draft.settings)
        except OSError as exc:
            # The change is still unsaved; only the automatic save stops until the next change.
            self._refused_state = self._form_state()
            QMessageBox.critical(self, "Settings", f"Could not save config: {exc}")
            return False
        i18n.set_language(config.data["language"])
        self._loaded_state = self._form_state()
        self._refused_state = None
        return True

    def _store_app_settings(self, settings: dict[str, Any]) -> None:
        """Copy the application controls into a detached settings draft."""
        state = self._form_state()
        for key in ("download_speed_limit", "check_holds", "inhibit_sleep", "steam_deck_mode"):
            if self._loaded_state is not None and state[key] != self._loaded_state[key]:
                settings[key] = state[key]
        chosen = self.language.currentData() or i18n.DEFAULT_LANGUAGE
        followed = getattr(self, "_language_followed", None)
        settings["language"] = None if followed is not None and chosen == followed else chosen
        settings["check_updates"] = bool(self.check_updates.isChecked())
        settings["check_notices"] = bool(self.check_notices.isChecked())
        settings["notify_when_done"] = bool(self.notify_when_done.isChecked())
        settings["keep_in_tray"] = bool(self.keep_in_tray.isChecked())
        settings[tray.TRAY_ICON_KEY] = tray.tray_icon_choice(self.tray_icon.currentData())
        settings["sandbox_steam_runtime"] = bool(self.sandbox_steam_runtime.isChecked())
        settings["sidebar_hide_uninstalled"] = bool(self.hide_uninstalled.isChecked())
        if self.default_monitor.currentData():
            settings["default_monitor"] = self.default_monitor.currentData()
        else:
            settings.pop("default_monitor", None)
        if self.gpu.currentData():
            settings["gpu"] = self.gpu.currentData()
        else:
            settings.pop("gpu", None)

    def _confirm_environment(self, data: dict[str, Any]) -> bool:
        """Ask before saving a changed, non-empty Environment; True means go ahead.

        A wrong variable can stop a game launching, so a change needs a deliberate
        yes. Unchanged or cleared text never asks.
        """
        editor = self._option_widgets.get("extra_env")
        if editor is None:
            return True
        new = _text_to_env(editor.toPlainText())
        old = self._option_value(data, "extra_env")
        if not new or new == (old if isinstance(old, dict) else {}):
            return True
        answer = QMessageBox.question(
            self,
            "Change Environment?",
            "These variables change how the game starts, and a wrong one can stop it "
            "from launching. Keep them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _unsafe_folder_message(self, data: dict[str, Any]) -> str:
        """Why a changed Wine prefix or game folder cannot be saved, or ``""`` (#851).

        Only a value the user just changed is judged, so a folder saved earlier does not block
        saving other settings.
        """
        from ...core import prefixguard

        for key in ("prefix", "wineprefix", "install_dir"):
            editor = self._option_widgets.get(key)
            if editor is None or not hasattr(editor, "text"):
                continue
            value = editor.text().strip()
            # An old profile keeps its prefix under the beta alias "wineprefix" (shown in the
            # prefix box), so an unchanged alias value is not a new choice either.
            # Launch also reads both from the older ``extra`` mapping.
            saved = self._option_value(data, key)
            if not value or value == str(saved or "").strip():
                continue
            reason = prefixguard.unsafe_reason(
                value,
                profiles=self._config.profiles if self._config is not None else None,
                own=self._profile,
                as_prefix=key in ("prefix", "wineprefix"),
            )
            if reason:
                return prefixguard.explain(value, reason)
            # The Flatpak must be able to reach a game folder in every flow, not only Add Game.
            out_of_reach = flatpakfs.unreachable_reason(value)
            if out_of_reach:
                return out_of_reach
            if key in ("prefix", "wineprefix"):
                no_prefix = prefixguard.destination_problem(value)
                if no_prefix:
                    return no_prefix
        return ""

    def save(self) -> None:
        if self._config is not None and self._app_only:
            self._save_app_only()
            return
        if self._config is None or not self._profile:
            self.cancelled.emit()
            return
        config = self._config
        try:
            data = config.profile(self._profile)
        except KeyError:
            self.cancelled.emit()
            return

        backend = self._backend_kind
        catalog = gamefolders.in_model(data)
        if backend not in kinds():
            QMessageBox.critical(
                self,
                "Settings",
                f"{backend!r} is not a backend this build knows, so this game's "
                "settings cannot be saved.",
            )
            return

        refusal = "" if catalog else self._unsafe_folder_message(data)
        if refusal:
            QMessageBox.critical(self, "Settings", refusal)
            return

        runner_text = self.runner.currentText().strip()
        index = self.runner.currentIndex()
        if index >= 0 and runner_text == self.runner.itemText(index):
            runner_value = self.runner.currentData()
        else:
            # The user typed a custom runner path/tag.
            runner_value = runner_text

        if not self._confirm_environment(data):
            return
        if self._refuse_broken_values(backend, runner_text, index):
            return

        old_tier = self._current_quality(config, self._profile)
        warnings: list[str] = []
        install_dir_option = any(
            option.key == "install_dir" for option in self._backend_options(backend)
        )
        try:
            with config.edit_settings(self._profile) as draft:
                data = draft.profile
                assert data is not None
                data["title"] = self.title.text().strip()
                data["backend"] = backend
                if install_dir_option and not catalog:
                    self._store(data, "install_dir", self.install_dir.text().strip())
                self._store(data, "runner", str(runner_value or ""))
                # A picked image is copied into Nadare's own folder (#1244): the Flatpak cannot
                # read most of the home folder, and a document-portal path is fragile.
                data["custom_background"] = artwork_core.keep_custom_image(
                    self.background.text().strip(),
                    self._profile,
                    previous=str(data.get("custom_background") or ""),
                )

                option_backend = self._option_backend(data["backend"], data)
                for option in self._backend_options(data["backend"]):
                    if option.key in ("install_dir", "runner"):
                        continue
                    if catalog and option.key in gamefolders.FOLDER_KEYS:
                        continue  # one location, changed only by Change location / Move
                    editor = self._option_widgets.get(option.key)
                    if editor is None:
                        continue
                    existing = self._option_value(data, option.key)
                    value = self._read_editor(option, editor, warnings)
                    default = self._option_default(option, option_backend)
                    if option.key == "graphics_api" and value == default:
                        # An explicit selection can force a switch. Keep the original launch
                        # behavior on unrelated saves, including legacy auto (#2468).
                        if existing in (None, "", graphicsapi.AUTOMATIC, default):
                            continue
                        if graphicsapi.removed_note(data["backend"], existing):
                            value = None
                    if option.key in getattr(option_backend, "always_saved_options", ()):
                        self._store(data, option.key, value)
                    elif self._is_default_option_value(option, value, default) and not (
                        existing not in (None, "", {}, [])
                        and existing != default
                    ):
                        # Defaults (and empty text) are not persisted; the backend
                        # already falls back to them when the key is absent.
                        self._store(data, option.key, "")
                    else:
                        self._store(data, option.key, value)
                self.options_note.setText("  ".join(warnings))

                from ...core import artwork

                own_cover = artwork.keep_custom_image(
                    self.cover.text().strip(), self._profile, previous=_own_cover(data)
                )
                if own_cover:
                    artwork.apply(data, own_cover)
                elif _own_cover(data):  # cleared: back to the game's own
                    data.pop("cover", None)
                    artwork.art_source(data).pop("cover", None)
                if data["custom_background"]:
                    artwork.set_art_source(data, "custom_background", artwork.SOURCE_USER)
                else:
                    artwork.art_source(data).pop("custom_background", None)
                data["remember_me"] = bool(self.remember.isChecked())
                self._store_app_settings(draft.settings)
                for kind, path in self._pending_art.items():
                    artwork.record_thirdparty(data, path, kind)
        except ProfileRemovedElsewhere:
            # Another window or `nadare remove` took this game away while the form was open;
            # saving would bring it back (user sim r3b05 F1). Nothing was written.
            self._loaded_state = self._form_state()
            QMessageBox.information(
                self,
                i18n.tr("Settings"),
                i18n.tr(
                    "This game was removed by another Nadare window or command while its "
                    "settings were open, so nothing was saved. Add it again to use it."
                ),
            )
            self.cancelled.emit()
            return
        except OSError as exc:
            QMessageBox.critical(self, "Settings", f"Could not save config: {exc}")
            return
        data = config.profile(self._profile)
        self._pending_art = {}
        i18n.set_language(config.data["language"])
        self.note.setText(f"Saved to {config.path}")
        new_tier = self._current_quality(config, self._profile)
        if not old_tier or not new_tier:
            old_tier = new_tier  # not a game with a quality Nadare downloads
        quality_note = ""
        if old_tier != new_tier and self._tier_complete(config, self._profile, new_tier):
            # Back to a tier that is already installed (e.g. undoing #1332's stray SD): nothing
            # to download and nothing to ask (stress round 2, r2).
            old_tier = new_tier
        if old_tier != new_tier:
            quality_note = (
                f"The {new_tier.upper()} files are downloaded by Update (the game page shows it as "
                f"an update); until then the game keeps starting with the files it has. Nadare "
                f"offers to remove the {old_tier.upper()} files once that is done."
            )
        self._loaded_state = self._form_state()
        profile = self._profile
        self.saved.emit(profile)
        if old_tier != new_tier and self._ask_download_now(new_tier):
            # Now: the main window runs the normal Update (same questions as its button).
            self.download_requested.emit(profile)
            quality_note = ""
        if warnings:
            if quality_note:
                warnings.append(quality_note)
            # The page closes on ``saved``, so the inline note is never seen: say it here.
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                "Settings saved",
                "Your settings were saved, but please check:\n\n- " + "\n- ".join(warnings),
                QMessageBox.StandardButton.Ok,
                self.window(),
            )
            box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            box.open()  # non-blocking
        elif quality_note:
            # The page has already closed, so the side status is where this can be read.
            self.notice.emit(self._profile, quality_note)

    def _ask_download_now(self, tier: str) -> bool:
        """Ask whether to download a newly chosen quality now; ``False`` is "Later"."""
        answer = QMessageBox.question(
            self.window(),
            "Download the new quality?",
            f"Download the {tier.upper()} files now? This can be tens of GB.\n\n"
            "Later: the game page shows it as an update, and the game keeps starting with the "
            "files it already has.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    @staticmethod
    def _current_quality(config: Any, profile: str) -> str:
        """The quality or edition ``profile`` is set to; ``""`` for a game without one."""
        try:
            from ...core.backends import create as create_backend

            current = getattr(create_backend(profile, config), "current_quality", None)
            return str(current()) if callable(current) else ""
        except Exception:  # noqa: BLE001 - a game that cannot be read has nothing to ask about
            return ""

    @staticmethod
    def _tier_complete(config: Any, profile: str, tier: str) -> bool:
        """Whether ``tier`` is already fully installed for ``profile`` (False if unsure)."""
        try:
            from ...core.backends import create as create_backend

            backend = create_backend(profile, config)
            complete = getattr(backend, "quality_complete", None)
            return bool(callable(complete) and complete(tier))
        except Exception:  # noqa: BLE001 - when unsure, ask as before
            return False
