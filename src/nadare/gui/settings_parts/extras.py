# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Small actions of the Settings page: open folders and links, fetch art, runners, uninstall
Nadare.

Split out of :mod:`nadare.gui.settings`; the code is unchanged.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path

from PyQt6.QtCore import QFile, QThreadPool, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QLineEdit,
    QMessageBox,
)

from ...core import app_uninstall, community, flatpakmove, gamerunner, steamdeck
from ...core import runners as runners_core
from .. import i18n
from ..library import count_text
from ..workers import CallTask

#: Label used for the "no runner" choice.
SYSTEM_WINE = "System Wine"


def _runner_label(
    path: Path, family: str = "", pin: runners_core.RunnerSpec | None = None
) -> str:
    """Picker label for an installed runner: tested builds are marked.

    A Steam build is marked as such and never called recommended: Nadare did not download or
    check it, and it runs only because the player picks it (#2165). ``pin`` is the game's own
    build (#2609): that one is recommended, and the family's is then only a tested one.
    """
    if runners_core.runner_source(path) == "steam":
        return f"{path.name} · from Steam (not checked by Nadare)"
    standing = runners_core.standing(path)
    if pin is not None and pin.tested and runners_core.matches_tag(path.name, pin.tested[0]):
        standing = "recommended"
    elif pin is not None and standing == "recommended":
        standing = "tested"
    if standing == "recommended" and runners_core.runner_family(path) != family:
        standing = "tested"
    if standing == "custom":
        return path.name
    return f"{path.name} · {standing}"


def discover_runners(
    kind: str = "",
    *,
    include_default: bool = True,
    deck_mode: bool = False,
    pin: runners_core.RunnerSpec | None = None,
) -> list[tuple[str, str]]:
    """Return ``(label, value)`` pairs for the runner picker.

    Value is a filesystem path for an installed Proton build. The empty value is
    the backend's default: its recommended (tested) runner, including for the
    generic Wine/Proton games. A custom Wine is chosen
    with the profile's ``wine_binary`` field, not from this picker.

    ``include_default=False`` is for a profile whose ``wine_binary`` is what will
    actually run: then the pinned DW-Proton is not an option at all. ``deck_mode``: Steam
    Deck mode applies to this game, so the default is its Deck runner (b29 final review).
    ``pin``: the build the signed file names for this game, which is then its default (#2609).
    """
    entries: list[tuple[str, str]] = []
    proton_default = kind in runners_core.PROTON_DEFAULT_BACKENDS
    family = ""
    if proton_default and include_default:
        family = runners_core.default_family(kind, deck_mode=deck_mode)
        own = pin.tested[0] if pin is not None and pin.tested else None
        tag = own or runners_core.pinned_tag(family) or "DW-Proton"
        entries.append((f"Default · recommended ({tag})", ""))
    seen: set[str] = set()
    for path in runners_core.all_runners():
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        entries.append((_runner_label(path, family, pin), key))
    if not proton_default:
        entries.append((SYSTEM_WINE, ""))
    return entries


def _is_runner_folder(value: str) -> bool:
    """Whether ``value`` is a Proton or Wine tree Nadare can start (a custom runner)."""
    return runners_core.looks_like_runner(value)


class ExtrasMixin:
    """Mixin for :class:`SettingsPage`; see the module text."""

    def _move_to_flatpak(self) -> None:
        """Move games and settings into the Flatpak (#1353), then close this Nadare."""
        from PyQt6.QtWidgets import QApplication

        config = getattr(self.window(), "config", None) or self._config
        if config is None:
            return
        why = flatpakmove.refusal(config)
        if why:
            QMessageBox.warning(self, "Move to the Flatpak", why)
            return
        data, _conf = flatpakmove.targets()
        answer = QMessageBox.question(
            self, "Move to the Flatpak",
            "Move your games and settings into the Nadare Flatpak?\n\n"
            f"They move to {data.parent.parent}. Nothing is copied or deleted: the folders "
            "are renamed. This Nadare then starts empty and closes now; open Nadare from the "
            "Flatpak to play.\n\nThere is no automatic way back.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            notes = flatpakmove.move(config)
        except (flatpakmove.MoveRefused, OSError) as exc:
            QMessageBox.warning(self, "Move to the Flatpak", str(exc))
            return
        QMessageBox.information(self, "Move to the Flatpak", "\n\n".join(notes))
        close = getattr(self.window(), "_close_for_good", None)
        if close is not None:
            close()  # a plain quit is refused by a window that closes to the tray
        else:
            QApplication.quit()

    def _uninstall_nadare(self) -> None:
        plan = app_uninstall.preview()
        if plan is None:
            QMessageBox.information(
                self, "Uninstall Nadare",
                "Nadare cannot remove itself here, so nothing was removed.\n\n"
                f"{app_uninstall.how_to_remove()}\n\n"
                "Your games, saves, accounts, runners and settings stay where they are.",
            )
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Uninstall Nadare")
        box.setText(
            "Move this AppImage to Trash?\n\n"
            f"{plan.path}\n\n"
            "Your games, saves, accounts, runners and settings will be kept. "
            "Other AppImage versions and shortcuts will be kept too.\n\n"
            "If you installed Nadare with Gear Lever or AppImageLauncher, cancel and "
            "remove it there instead, so its menu entry is also removed."
        )
        trash_button = box.addButton("Move to Trash", QMessageBox.ButtonRole.DestructiveRole)
        cancel_button = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        if box.clickedButton() is not trash_button:
            return
        try:
            app_uninstall.trash(plan, QFile.moveToTrash)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Could not uninstall Nadare", str(exc))
            return
        QMessageBox.information(
            self, "AppImage moved to Trash",
            "The AppImage is in Trash. Close Nadare when you have finished any running "
            "games or downloads. You can restore the AppImage from Trash.",
        )

    def _open_path(self, path: str, what: str) -> None:
        """Open ``path`` in the desktop's file manager/editor, or say why not."""
        text = path.strip()
        if not text:
            self.note.setText(f"No {what} is set yet.")
            return
        target = Path(os.path.expanduser(text))
        if not target.exists():
            self.note.setText(f"The {what} does not exist yet: {target}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _open_game_folder(self) -> None:
        self._open_path(self.install_dir.text(), "game folder")

    def _open_prefix_folder(self) -> None:
        editor = self._option_widgets.get("prefix")
        text = editor.text() if isinstance(editor, QLineEdit) else ""
        self._open_path(text or self._probed_prefix, "Wine prefix")

    def _open_discord(self) -> None:
        """Look up the invite off the GUI thread (it may ask the index), then open it."""
        self.discord_button.setEnabled(False)
        task = CallTask(community.discord_url)
        task.signals.done.connect(self._discord_ready)
        task.signals.failed.connect(lambda _message: self._discord_ready(None))
        QThreadPool.globalInstance().start(task)

    def _discord_ready(self, url: object) -> None:
        self.discord_button.setEnabled(True)
        if not community.is_discord_invite(url):
            url = community.DISCORD_FALLBACK  # never open anything that is not an invite
        QDesktopServices.openUrl(QUrl(str(url)))

    def _fetch_art(self) -> None:
        """Download cover art for the current profile off the GUI thread.

        ``artwork.fetch_all`` performs several blocking HTTPS queries; running it
        here would freeze the window for tens of seconds. The live profile is
        never handed to the worker (it records provenance, which would race a
        concurrent ``Config.save()``): it gets a deep copy and the result is
        applied on the GUI thread.
        """
        if self._config is None or not self._profile:
            return
        from ...core import artwork

        try:
            profile = self._config.profile(self._profile)
        except KeyError:
            return
        title = self.title.text().strip() or self._profile
        with self._config.locked():
            snapshot = copy.deepcopy(profile)
        profile_name = self._profile
        if self._fetch_button is not None:
            self._fetch_button.setEnabled(False)
        self.note.setText("Searching for artwork…")

        task = CallTask(lambda: artwork.fetch_all(snapshot, title=title), droppable=True)
        task.signals.done.connect(
            lambda found: self._on_art_fetched(profile_name, found)
        )
        task.signals.failed.connect(self._on_art_failed)
        QThreadPool.globalInstance().start(task)

    def _on_art_fetched(self, profile_name: str, found: object) -> None:
        """Apply a finished art fetch on the GUI thread."""
        if self._fetch_button is not None:
            self._fetch_button.setEnabled(True)
        if self._config is None or profile_name != self._profile:
            return  # the user moved on while the fetch was in flight
        paths = found if isinstance(found, dict) else {}
        if not paths:
            self.note.setText("No artwork found")
            return

        self._pending_art = dict(paths)
        cover = paths.get("cover") or next(iter(paths.values()))
        self.cover.setText(str(cover))
        self.note.setText(f"Fetched {count_text(len(paths), 'image')} to {Path(cover).parent}")
        self._search_reapply_soon()  # the Cover field now shows other text (#1855)

    def _on_art_failed(self, message: str) -> None:
        if self._fetch_button is not None:
            self._fetch_button.setEnabled(True)
        self.note.setText(f"Artwork fetch failed: {message}")

    def _runner_value(self) -> str:
        """The runner the form currently selects (a listed entry, or typed text)."""
        text = self.runner.currentText().strip()
        index = self.runner.currentIndex()
        if index >= 0 and text == self.runner.itemText(index):
            return str(self.runner.currentData() or "")
        return text

    def _open_runners_dialog(self) -> None:
        """Show the runner manager, then refresh the picker (a runner may be gone)."""
        from ..runners_dialog import ManageRunnersDialog

        # Judge "in use" by what the form shows now, not only what is saved: an
        # unsaved selection must not make the runner look unused.
        # Under the config lock: a worker saving meanwhile must not resize the dict mid-copy.
        profiles: dict = {}
        if self._config is not None:
            with self._config.locked():
                profiles = copy.deepcopy(self._config.profiles)
        if self._profile in profiles:
            profiles[self._profile]["runner"] = self._runner_value()
        dialog = ManageRunnersDialog(profiles, self)
        dialog.exec()
        self.disk_space_panel.mark_stale()  # a runner may be gone: count again when shown
        # The default entry's data is ""; falling back to its label would persist the label.
        self._reload_runners(self._runner_value())

    def _open_runners_from_card(self) -> None:
        """The Disk space card's Manage runners: the same dialog, then count again (#1417)."""
        self._open_runners_dialog()
        self.disk_space_panel.refresh()

    def app_only(self) -> bool:
        """Whether the page shows Nadare's own settings and no game's."""
        return self._app_only

    def _tab_shown(self, index: int) -> None:
        # Switching to the tab because a search found its first hit must not start a
        # disk walk; only a real tab click does. The clear-time switch back is quiet too.
        if index == self._app_tab and not self._search_applying:
            self.disk_space_panel.refresh_if_stale()

    def _runner_profile(self) -> dict[str, object]:
        """What decides this game's own runner build (#2609): its kind and where it is."""
        profile: dict[str, object] = {"backend": getattr(self, "_backend_kind", "")}
        config = getattr(self, "_config", None)
        name = getattr(self, "_profile", None)
        if config is not None and name:
            try:
                saved = config.profile(name)
            except KeyError:
                return profile
            for key in ("install_dir", "prefix", "wineprefix"):
                if value := runners_core.profile_value(saved, key):
                    profile[key] = value
        return profile

    def _update_runner_behind(self) -> None:
        """Say when the build this game is fixed to is older than the tested pin (#1595)."""
        label = getattr(self, "runner_behind", None)
        if label is None:
            return
        index = self.runner.currentIndex()
        text = self.runner.currentText()
        listed = index >= 0 and self.runner.itemText(index) == text
        value = self.runner.itemData(index) if listed else text
        profile = {**self._runner_profile(), "runner": str(value or "")}
        config = getattr(self, "_config", None)
        name = getattr(self, "_profile", None)
        if config is not None and name:
            try:
                wine = runners_core.profile_value(config.profile(name), "wine_binary")
            except KeyError:
                wine = None
            if wine:
                profile["wine_binary"] = wine
        settings = getattr(config, "data", None)
        other = gamerunner.needs_family(
            profile, settings if isinstance(settings, dict) else None
        )
        if other is not None:
            _used, family, tag = other
            label.setText(
                i18n.tr("This game needs {family}. It was tested with {tag}.",
                        family=runners_core.RUNNERS[family].name, tag=tag)
            )
            self._set_widget_visible(label, True)
            return
        behind = runners_core.behind_pin(profile)
        if behind is None:
            label.setText("")
            self._set_widget_visible(label, False)
            return
        build, tag = behind
        label.setText(
            f"This game is set to {build}; the recommended build is now {tag}. "
            "Choose the recommended build to follow new tested releases."
        )
        self._set_widget_visible(label, True)

    def _reload_runners(self, selected: str) -> bool:
        """Refill the picker and select ``selected``; False when it is not a listed runner."""
        self.runner.clear()
        data = getattr(getattr(self, "_config", None), "data", None)
        deck = steamdeck.applies(data if isinstance(data, dict) else {}, self._backend_kind)
        default = runners_core.default_family(self._backend_kind, deck_mode=deck)
        own = gamerunner.pin_args(ExtrasMixin._runner_profile(self), default)
        entries = discover_runners(self._backend_kind, deck_mode=deck, **own)
        if not getattr(self, "_runner_default_applies", True):
            # An explicit wine_binary runs instead of the default pinned runner.
            entries = [
                (label, value)
                for label, value in entries
                if not (value == "" and label.startswith("Default · recommended"))
            ]
        for label, value in entries:
            self.runner.addItem(label, value)
        index = self.runner.findData(selected) if selected else -1
        matched = index >= 0
        if index < 0 and selected in runners_core.RUNNERS:
            # A family id (``"dwproton"``) means that family's pinned, tested build.
            profile = ExtrasMixin._runner_profile(self)
            tag = gamerunner.tag_for(profile, selected) or selected
            label = "recommended" if selected == default else "tested"
            self.runner.insertItem(0, f"{tag} · {label} (pinned)", selected)
            index = 0
            matched = True
        elif index < 0 and selected in ("latest", "auto"):
            # resolve_runner() understands these aliases; they are not broken.
            self.runner.insertItem(0, f"{selected.title()} installed runner", selected)
            index = 0
            matched = True
        elif index < 0 and selected and _is_runner_folder(selected):
            # A Proton tree of the user's own (not in Nadare's list) works: say so (#331 F-10).
            name = Path(os.path.expanduser(selected)).name
            self.runner.insertItem(0, f"Custom · {name}", selected)
            index = 0
            matched = True
        elif index < 0 and selected:
            self.runner.insertItem(0, f"Missing · {selected}", selected)
            index = 0
        if index < 0:
            index = self.runner.findData("")
            matched = True
        self.runner.setCurrentIndex(max(0, index))
        if (edit := self.runner.lineEdit()) is not None:
            edit.setCursorPosition(0)  # a narrow box shows the start of a long name, not its end
        return matched
