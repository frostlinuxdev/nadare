# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Removing a game from the library.

Split out of :mod:`nadare.gui.main_window`; the code is unchanged.
"""

from __future__ import annotations

import copy
import logging
import textwrap

from PyQt6 import sip
from PyQt6.QtCore import (
    QThreadPool,
    QUrl,
)
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialogButtonBox,
    QGridLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...core import (
    backends,
    diskspace,
    paths,
    process,
    shortcuts,
)
from ...core.config import Config
from .. import clickguard
from ..i18n import tr
from ..workers import CallTask

log = logging.getLogger("nadare.gui.main_window")


def _removal_reason_text(reason: str) -> str:
    """Turn ``core/removal.py``'s internal reasons into plain language (#351 F-15)."""
    text = (reason or "").strip()
    fixed = {
        "is a symlink": "it is a link to another folder",
        "is a mount point": "it is a separate disk or drive",
        "is home or an ancestor of home": "it contains your home folder",
        "is inside nadare's own directories": "it is inside Nadare's own folder",
    }
    if text in fixed:
        return fixed[text]
    if text.startswith("shared with "):
        return f"another game ({text.removeprefix('shared with ')}) also uses it"
    return text or "Nadare cannot safely delete it"


class RemovalMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    def _on_remove_requested(
        self, profile: str, preselect: frozenset[str] = frozenset(),
    ) -> None:
        """Confirm, then remove ``profile`` from the library (files kept by default).

        ``preselect`` ticks those trees (``install_dir``, ``prefix``) when they are safe to delete.
        """
        if sip.isdeleted(self) or profile not in self.config.profiles:
            return
        if self._removal_waits(profile):
            return
        title = str(self.config.profiles[profile].get("title") or profile)
        data_dir = paths.profiles_dir() / profile
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Uninstall or remove game")
        box.setText(f"Remove {title} from Nadare?")
        info = (
            "This removes the game from your library, its shortcuts and its saved login. "
            "Your game files are kept unless you tick them below; to uninstall the game, "
            "tick its game folder and Wine prefix, and Nadare asks once more before deleting."
        )
        note = backends.removal_note(
            str(self.config.profiles[profile].get("backend") or "")
        )
        if note:
            info = f"{info}\n\n{note}"
        snap_status = (
            self._snapshot(profile).get("status") if hasattr(self, "_snapshot") else None
        )
        snap_data = getattr(snap_status, "data", None)
        storage_reason = (
            snap_data.get("storage_reason") if isinstance(snap_data, dict) else None
        )
        storage_missing = bool(
            isinstance(snap_data, dict)
            and snap_data.get("storage_missing") is True
            and storage_reason == "missing_folder"
        )
        if storage_missing:
            missing_note = tr(
                "This game's drive or folder is not available. Removing it only removes the "
                "profile, shortcuts and saved sign-in from Nadare; your game files on the "
                "unmounted drive are left untouched."
            )
            info = f"{info}\n\n{missing_note}"
        box.setInformativeText(info)
        # One idea per line, the path on a line of its own: a single long line made the box
        # wider than the screen and cut the end off (b23-rc4 click-through).
        delete_data = QCheckBox(
            "Also delete Nadare's logs and settings for this game\n"
            f"{data_dir}\n"
            "(game files are only deleted if you tick them below)"
        )
        delete_data.setToolTip(str(data_dir))
        box.setCheckBox(delete_data)
        # Optional: the game's own install folder / Wine prefix, each opt-in and
        # refused (shown disabled with the reason) when it is not safe to delete.
        from ...core import removal

        tree_boxes: dict[str, QCheckBox] = {}
        extra = QWidget()
        extra_layout = QVBoxLayout(extra)
        extra_layout.setContentsMargins(0, 0, 0, 0)
        labels = {
            "install_dir": "game install folder",
            "prefix": "Wine prefix",
            "wineprefix": "Wine prefix",
            "prefix_backup": "old prefix backup",
        }
        for tree in removal.removable_trees(self.config, profile):
            name = labels.get(tree.key)
            if name is None and tree.key.startswith("prefix_backup"):
                name = "old prefix backup"
            label = f"Also delete the {name or tree.key}\n{tree.path}"
            check = QCheckBox(label)
            unowned = not tree.safe and tree.reason == removal._NOT_CREATED
            if unowned:
                check.setEnabled(False)
                check.setText(f"{name or tree.key}\n{tree.path}")
                check.setToolTip(str(tree.path))
            elif not tree.safe:
                why = _removal_reason_text(tree.reason)
                check.setEnabled(False)
                check.setToolTip(f"Not deleted: {why}")
                kept = textwrap.fill(f"Not deleted, kept: {why}", 90)
                check.setText(f"{label}\n{kept}")
            elif tree.key in preselect:
                check.setChecked(True)
            tree_boxes[tree.key] = check
            extra_layout.addWidget(check)
            if unowned:
                reason = tr("Nadare keeps this folder because it has no record of creating it.")
                size = QLabel(reason)
                size.setWordWrap(True)
                extra_layout.addWidget(size)
                open_button = QPushButton(tr("Open folder"))
                url = QUrl.fromLocalFile(str(tree.path))
                open_button.clicked.connect(lambda _, u=url: QDesktopServices.openUrl(u))
                extra_layout.addWidget(open_button)
                task = CallTask(lambda path=tree.path: diskspace.tree_bytes(path))
                task.signals.done.connect(
                    lambda n, label=size, reason=reason: None if sip.isdeleted(label) else
                    label.setText(f"{reason}  ≈ {diskspace.human_size(n)}")
                )
                QThreadPool.globalInstance().start(task)
        if tree_boxes:
            layout = box.layout()
            buttons = box.findChild(QDialogButtonBox)
            if isinstance(layout, QGridLayout) and buttons is not None:
                # Above the buttons, not under them: take the button row out and put it back last.
                index = layout.indexOf(buttons)
                _row, column, _rows, columns = layout.getItemPosition(index)
                layout.removeWidget(buttons)
                end = layout.rowCount()
                layout.addWidget(extra, end, 0, 1, layout.columnCount())
                layout.addWidget(buttons, end + 1, column, 1, columns)
            elif layout is not None:
                layout.addWidget(extra, layout.rowCount(), 0, 1, layout.columnCount())
        box.setStandardButtons(QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes)
        confirm = box.button(QMessageBox.StandardButton.Yes)
        confirm.setText("Remove")

        def name_the_action() -> None:
            # Say what the click will do: deleting game files is an uninstall (#951).
            ticked = any(check.isChecked() for check in tree_boxes.values())
            label = (
                "Uninstall" if ticked else (tr("Remove anyway") if storage_missing else "Remove")
            )
            confirm.setText(label)

        for check in tree_boxes.values():
            check.toggled.connect(name_the_action)
        name_the_action()  # ``preselect`` may already have ticked some
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if preselect:
            # After a stop this opens when the job ends, not when a button is pressed: a click
            # or key meant for the page must not answer it.
            clickguard.hold_clicks(box)
        try:
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
            chosen = [key for key, check in tree_boxes.items() if check.isChecked()]
            if chosen:
                paths_text = "\n".join(
                    str(t.path)
                    for t in removal.removable_trees(self.config, profile)
                    if t.key in chosen
                )
                answer = QMessageBox.warning(
                    self,
                    "Delete game files?",
                    "This permanently deletes these folders and everything in them:\n\n"
                    f"{paths_text}\n\nThis cannot be undone.",
                    QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes,
                    QMessageBox.StandardButton.Cancel,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            # The questions may have been open for long: an automatic update can have started
            # behind them, or another Nadare removed the game.
            if profile not in self.config.profiles or self._removal_waits(profile):
                return
            self._remove_game(
                profile,
                delete_data.isChecked(),
                chosen,
                allow_missing_storage=storage_missing and not chosen,
            )
        finally:
            # Parented to the window, the box would otherwise stay alive (hidden) after the
            # dialog closes and pile up; let the event loop reap it.
            box.deleteLater()

    def _removal_waits(self, profile: str) -> bool:
        """Say so and return True while other work on ``profile`` is running."""
        predownloads = getattr(self, "predownloads", None)
        if profile not in self._busy and not (predownloads and predownloads.is_busy(profile)):
            return False
        QMessageBox.information(
            self,
            "Remove game",
            f"{self._game_title(profile)} is busy. Stop it first, then remove it.",
        )
        return True

    def _remove_game(
        self,
        profile: str,
        delete_data: bool,
        delete_trees: list[str] | None = None,
        *,
        allow_missing_storage: bool = False,
    ) -> None:
        """Run the slow cleanup off the GUI thread, then drop the profile here."""
        from ...core import removal

        # The worker deletes files but cannot persist the profile change, so make
        # sure that final save can succeed before anything irreversible happens. The same
        # save records the folders about to go, so an Uninstall cut short by a crash shows
        # as unfinished and can be finished (audit 11-30, #2010).
        try:
            with self.config.locked():
                earlier = None
                if profile in self.config.profiles:
                    earlier = removal.record_pending(self.config, profile, delete_trees or ())
                try:
                    self.config.save()
                except OSError:
                    removal.clear_pending(self.config, profile, earlier)
                    raise
        except OSError as exc:
            title = self._game_title(profile)
            self._say_error(f"Could not remove {title}: {exc}")
            QMessageBox.critical(self, "Remove game", f"Could not save config: {exc}")
            return

        self._earlier_removals[profile] = earlier  # put back when this one is refused
        self._busy[profile] = "remove"
        if profile == self._current_profile:
            # The page says REMOVING… instead of offering its button again (round 3: a retired
            # game's REMOVE THIS GAME… stayed enabled while its own removal ran).
            self.game.set_busy("remove")
        self._set_side_status(f"Removing {self._game_title(profile)}…")

        # The worker does not read the live Config: a Settings save on this
        # thread could resize ``profiles`` while removal iterates it (#27). A
        # deep copy is taken under the lock, so the worker sees one consistent
        # snapshot and the profile itself is still dropped here.
        with self.config.locked():
            worker_config = Config(
                path=self.config.path, data=copy.deepcopy(self.config.data)
            )

        def run() -> object:
            return removal.remove_game(
                worker_config,
                profile,
                delete_data=delete_data,
                delete_trees=delete_trees or (),
                drop_profile=False,
                save=False,
                allow_missing_storage=allow_missing_storage,
                desktop_dir=shortcuts.desktop_dir(),
            )

        task = CallTask(run)
        task.signals.done.connect(lambda result: self._on_game_removed(profile, result))
        task.signals.failed.connect(lambda message: self._on_remove_failed(profile, message))
        QThreadPool.globalInstance().start(task)

    def _on_game_removed(self, profile: str, result: object) -> None:
        if sip.isdeleted(self) or self._closing:
            return
        title = self._game_title(profile)
        self._busy.pop(profile, None)
        if self._removal_changed_nothing(result):
            # Refused up front (the game runs, another Nadare command holds it): the game is
            # exactly as it was, so a paused download and its page state stay (round 1 low).
            self._forget_pending_removal(profile)
            if profile == self._current_profile:
                self.game.fail("Not removed: nothing was deleted.", quiet=True)
            self._restore_paused_page(profile)
            self._set_side_status(f"{title} was not removed")
            self._start(profile, "status", silent=True)
            warnings = list(getattr(result, "warnings", []) or [])
            if warnings:
                QMessageBox.warning(self, "Remove game", "\n".join(warnings))
            return
        removed_kind = str((self.config.profiles.get(profile) or {}).get("backend") or "")
        self.controller.forget(profile)
        self._automatic.forget(profile)  # also when the entry stays because files did
        self._forget_found_copy(profile)
        self._snapshots.pop(profile, None)
        self._status_errors.pop(profile, None)
        self._verify_failures.pop(profile, None)
        self._remember_notice.pop(profile, None)
        self._remember_watching.discard(profile)
        self._remember_pending.discard(profile)
        self._earlier_removals.pop(profile, None)
        save_error = ""
        if not getattr(result, "profile_kept", False):
            with self.config.locked():  # a worker's save must not land between these
                # Shallow: on a failed save the same live profile dicts go back.
                before = self.config.profiles.copy()
                before_active = self.config.data.get("active_profile", "")
                try:
                    self.config.remove_profile(profile)
                    self.config.save()
                except OSError as exc:
                    # Not persisted: put the profile back so memory matches disk.
                    self.config.profiles.clear()
                    self.config.profiles.update(before)
                    self.config.data["active_profile"] = before_active
                    save_error = str(exc)
        warnings = list(getattr(result, "warnings", []) or [])
        # A removal can take minutes: only leave the page when it is this game's own (#2808).
        own_page = profile == self._current_profile
        self.refresh_library()
        if own_page:
            self.show_library()
        kept = getattr(result, "profile_kept", False)
        if save_error:
            self._say_error(f"Could not remove {title}: {save_error}")
        else:
            self._set_side_status(
                f"{title} was kept (some files could not be deleted)"
                if kept
                else f"Removed {title}"
            )
        if save_error:  # after the pages are right: the box waits for the user (#2809)
            QMessageBox.critical(self, "Remove game", f"Could not save config: {save_error}")
        if warnings:
            QMessageBox.warning(self, "Remove game", "\n".join(warnings))
        if not kept and not save_error:
            from ..signin_offer import after_removal

            after_removal(self, self.config, removed_kind)

    def _forget_pending_removal(self, profile: str) -> None:
        """Nothing was deleted: the record saved before the worker started is not true.

        One an earlier, cut-off Uninstall left is, and comes back.
        """
        from ...core import removal

        earlier = self._earlier_removals.pop(profile, None)
        try:
            with self.config.locked():
                current = self.config.profiles.get(profile) or {}
                if not earlier and "removal_pending" not in current:
                    return
                removal.clear_pending(self.config, profile, earlier)
                self.config.save()
        except OSError:
            # Kept on disk: the game page lists only recorded folders that still exist, and
            # the next Uninstall writes it afresh.
            pass

    def _on_remove_failed(self, profile: str, message: str) -> None:
        if sip.isdeleted(self) or self._closing:
            return
        self._busy.pop(profile, None)
        if profile == self._current_profile:
            self.game.fail(message, quiet=True)
        # Only the profile-lock refusal comes before any deletion (round 6: a shortcut that
        # cannot be written fails after the trees went).
        if message == process.OPERATION_BUSY.format(name=profile):
            self._forget_pending_removal(profile)
            self._restore_paused_page(profile)
        title = self._game_title(profile)
        self._say_error(f"Could not remove {title}")
        self.refresh_library()
        QMessageBox.critical(self, "Remove game", f"Could not remove {title}: {message}")
