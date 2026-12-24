# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Manage the Proton runners Nadare has downloaded: see them, delete the unused ones."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import gamerunner, runners, runneruse
from ..core.catalogspecs import CATALOG
from ..core.events import Cancel, Cancelled
from . import i18n

COLUMNS = ("Runner", "Status", "Size", "Used by", "")
#: Left and right padding of a table cell in the theme.
CELL_PADDING = 8

#: Shown before the first download, when there is no runner to list yet.
EMPTY_RUNNERS_TEXT = (
    "No runners downloaded by Nadare yet. One arrives with the first game install "
    "that needs it; Nadare downloads the recommended build for you."
)


def human_size(size: int) -> str:
    """``1.6 GiB`` style size (the app-wide format), in the UI language."""
    return i18n.format_size(size)


#: ``runners.standing`` -> the Status column.
_STATUS = {
    "recommended": "recommended (tested)",
    "older": "older build",
    "untested": "newer (untested)",
    "custom": "custom",
}


def status_text(path: Path) -> str:
    standing = runners.standing(path)
    kinds = gamerunner.tested_kinds(path) if standing in ("older", "untested") else []
    if kinds:  # a build the signed file names for one game (#2609)
        titles = [game.title for game in CATALOG if game.kind in kinds]
        return f"tested for {titles[0]}" if len(titles) == 1 else f"tested for {len(kinds)} games"
    return _STATUS[standing]


class _Worker(QObject):
    """Usage, sizes and deletions run off the GUI thread; results come back as signals."""

    usage_ready = pyqtSignal(int, object, object)  # generation, usage, unused
    size_ready = pyqtSignal(str, object)  # bytes: a Qt int is 32-bit
    deleted = pyqtSignal(str, bool)


class RunnerDownload(QDialog):
    """Install a verified runner in Nadare's own data directory (#2528)."""

    update_progress = pyqtSignal(object)
    result_ready = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("Download runner"))
        self.setMinimumWidth(460)
        self._cancel = None
        self.family = QComboBox()
        self.family.setAccessibleName(i18n.tr("Runner family"))
        self.family.addItem(i18n.tr("DW-Proton"), "dwproton")
        self.family.addItem(i18n.tr("GE-Proton"), "ge")
        self.latest = QCheckBox(i18n.tr("Get the newest release instead (untested)"))
        self.progress = QProgressBar()
        self.progress.hide()  # an empty bar before the download starts says nothing
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.download = QPushButton(i18n.tr("Download"))
        cancel = QPushButton(i18n.tr("Cancel"))
        self.download.setObjectName("Primary")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        heading = QLabel(i18n.tr("Download a tested release"))
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        for widget in (self.family, self.latest, self.progress, self.status):
            layout.addWidget(widget)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.download)
        layout.addLayout(buttons)
        self.download.clicked.connect(self._start)
        cancel.clicked.connect(self.reject)
        self.update_progress.connect(self._progress)
        self.result_ready.connect(self._finish)

    def reject(self):
        if self._cancel is not None:
            self._cancel.cancel()
            self.status.setText(i18n.tr("Cancelling…"))
            return
        super().reject()

    def _start(self):
        self._cancel = Cancel()
        for widget in (self.family, self.latest, self.download):
            widget.setEnabled(False)
        self.status.setText(i18n.tr("Downloading…"))
        self.progress.setRange(0, 0)
        self.progress.show()
        threading.Thread(
            target=self._install, args=(self.family.currentData(), self.latest.isChecked()),
            daemon=True,
        ).start()

    def _install(self, family, latest):
        try:
            runners.install(
                family, latest=latest, emit=self.update_progress.emit, cancel=self._cancel
            )
        except Cancelled:
            self.result_ready.emit(i18n.tr("Download cancelled."))
        except Exception as exc:  # noqa: BLE001 - keep the dialog available for retry
            self.result_ready.emit(str(exc) or i18n.tr("Download failed."))
        else:
            self.result_ready.emit("")

    def _progress(self, event):
        if event.message:
            self.status.setText(event.message)
        if event.progress is not None:
            self.progress.setRange(0, 100)
            self.progress.setValue(round(100 * event.progress))

    def _finish(self, error):
        self._cancel = None
        if not error:
            self.accept()
            return
        self.progress.setRange(0, 100)
        self.progress.reset()
        self.progress.hide()
        self.status.setText(error)
        for widget in (self.family, self.latest, self.download):
            widget.setEnabled(True)


class ManageRunnersDialog(QDialog):
    """Lists the runners in Nadare's own folder and deletes the ones no profile uses."""

    def __init__(
        self,
        profiles: Mapping[str, Mapping[str, Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Manage runners")
        self.setMinimumWidth(700)
        self._profiles = profiles
        # No parent: the measuring and deleting threads emit on it, and as a child it died with
        # the dialog under a running emit (segfault in _measure, CI 2026-11-26). Each thread's
        # bound method keeps it alive; the connections to the dialog go when the dialog does.
        self._worker = _Worker()
        self._worker.usage_ready.connect(self._on_usage)
        self._worker.size_ready.connect(self._on_size)
        self._worker.deleted.connect(self._on_deleted)
        self._rows: dict[str, int] = {}
        self._buttons: dict[str, QPushButton] = {}
        self._usage: dict[str, list[str]] = {}
        self._usage_ready = False
        self._unused: list[Path] = []
        self._generation = 0
        self._missing: list[Path] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        heading = QLabel("Proton runners downloaded by Nadare")
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        note = QLabel(
            "The recommended build is the one Nadare has tested. A runner that a game "
            "uses cannot be deleted; one that is not used is safe to remove, and the "
            "recommended build is downloaded again the next time a game needs it."
        )
        note.setObjectName("Subtitle")
        note.setWordWrap(True)
        layout.addWidget(note)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(48)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)  # set in _fit_buttons
        layout.addWidget(self.table, 1)

        self.empty_label = QLabel(EMPTY_RUNNERS_TEXT)
        self.empty_label.setObjectName("Muted")
        self.empty_label.setWordWrap(True)
        layout.addWidget(self.empty_label)

        self.total_label = QLabel("")
        self.total_label.setObjectName("Muted")
        self.total_label.setWordWrap(True)
        layout.addWidget(self.total_label)

        footer = QHBoxLayout()
        self.cleanup_button = QPushButton("Delete unused runners")
        self.cleanup_button.setObjectName("GhostButton")
        self.cleanup_button.setToolTip(
            "Removes every runner no game uses, except the recommended build."
        )
        self.cleanup_button.clicked.connect(self._confirm_delete_unused)
        footer.addWidget(self.cleanup_button)
        footer.addStretch(1)
        download = QPushButton(i18n.tr("Download…"))
        download.clicked.connect(self._download)
        footer.addWidget(download)
        close = QPushButton("Close")
        close.setObjectName("GhostButton")
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        layout.addLayout(footer)

        self._sizes: dict[str, int] = {}
        self.reload()

    # ---- content -------------------------------------------------------------
    def _download(self):
        if RunnerDownload(self).exec():
            self.reload()

    def reload(self) -> None:
        """Rebuild the table from disk, then refresh usage in the background."""
        self._generation += 1
        generation = self._generation
        self._usage_ready = False
        self._unused = []
        installed = runners.nadare_runners()
        self.table.setRowCount(0)
        self._rows.clear()
        self._buttons.clear()
        for path in installed:
            row = self.table.rowCount()
            self.table.insertRow(row)
            key = str(path)
            self._rows[key] = row
            users = self._usage.get(key, [])
            self.table.setItem(row, 0, QTableWidgetItem(path.name))
            self.table.setItem(row, 1, QTableWidgetItem(status_text(path)))
            size = self._sizes.get(key)
            self.table.setItem(
                row, 2, QTableWidgetItem(human_size(size) if size is not None else "…")
            )
            self.table.setItem(row, 3, QTableWidgetItem(", ".join(users) if users else "—"))
            button = QPushButton("Delete")
            button.setObjectName("GhostButton")
            button.setMinimumWidth(96)
            if users:
                button.setEnabled(False)
                button.setToolTip("In use by: " + ", ".join(users))
            else:
                # Do not offer a delete until the background check says it is safe.
                button.setEnabled(False)
                button.setToolTip("Checking which games use this runner…")
            button.clicked.connect(lambda _checked=False, p=path: self._confirm_delete(p))
            self.table.setCellWidget(row, 4, button)
            self._buttons[key] = button
        self._fit_buttons()
        self.cleanup_button.setEnabled(False)
        self.cleanup_button.setText("Checking runners…")
        self.empty_label.setVisible(not installed)
        self.table.setVisible(bool(installed))
        self._update_total()
        self._missing = [p for p in installed if str(p) not in self._sizes]
        profiles = dict(self._profiles)
        threading.Thread(
            target=self._measure_usage, args=(generation, profiles), daemon=True
        ).start()

    def _fit_buttons(self) -> None:
        """Room for the widest button and the padding the theme puts around each cell, which
        the table leaves out when it sizes the column to its contents."""
        widths = []
        for button in self._buttons.values():
            button.ensurePolished()
            widths.append(max(button.minimumWidth(), button.sizeHint().width()))
        self.table.setColumnWidth(4, max(widths, default=0) + 2 * CELL_PADDING + 1)

    def _measure_usage(self, generation: int, profiles: Mapping[str, Mapping[str, Any]]) -> None:
        usage = runners.runner_usage(profiles)
        unused = sorted(
            Path(key)
            for key, users in usage.items()
            if not users and not runners.is_recommended(key)
        )
        try:
            self._worker.usage_ready.emit(generation, usage, unused)
        except RuntimeError:
            return  # the dialog closed while we were checking

    def _on_usage(self, generation: int, usage: object, unused: object) -> None:
        if generation != self._generation:
            return  # a newer reload already started
        self._usage = dict(usage) if isinstance(usage, dict) else {}
        self._unused = list(unused) if isinstance(unused, list) else []
        self._usage_ready = True
        self._apply_usage()
        if self._missing:
            missing, self._missing = self._missing, []
            threading.Thread(target=self._measure, args=(missing,), daemon=True).start()

    def _apply_usage(self) -> None:
        for key, row in self._rows.items():
            users = self._usage.get(key, [])
            self.table.setItem(row, 3, QTableWidgetItem(", ".join(users) if users else "—"))
            button = self._buttons.get(key)
            if button is None:
                continue
            button.setEnabled(not users)
            button.setToolTip("In use by: " + ", ".join(users) if users else "")
        self.cleanup_button.setEnabled(bool(self._unused))
        self.cleanup_button.setText(
            f"Delete unused runners ({len(self._unused)})"
            if self._unused
            else "Delete unused runners"
        )

    def _ensure_usage(self) -> None:
        """A direct delete before the background check finished gets a safe answer."""
        if self._usage_ready:
            return
        self._usage = runners.runner_usage(self._profiles)
        self._unused = sorted(
            Path(key)
            for key, users in self._usage.items()
            if not users and not runners.is_recommended(key)
        )
        self._usage_ready = True
        self._apply_usage()

    def _measure(self, paths_in: list[Path]) -> None:
        for path in paths_in:
            try:
                self._worker.size_ready.emit(str(path), runners.runner_size(path))
            except RuntimeError:
                return  # the dialog closed while we were measuring

    def _on_size(self, key: str, size: int) -> None:
        self._sizes[key] = size
        row = self._rows.get(key)
        if row is not None:
            self.table.setItem(row, 2, QTableWidgetItem(human_size(size)))
        self._update_total()

    def _update_total(self) -> None:
        if self._sizes:
            self.total_label.setText(f"Total: {human_size(sum(self._sizes.values()))}")
        else:
            self.total_label.setText("")

    # ---- deleting ------------------------------------------------------------
    def _confirm_delete(self, path: Path) -> None:
        size = self._sizes.get(str(path))
        extra = ""
        if runners.is_recommended(path):
            extra = "\n\nThis is the recommended build; it will be downloaded again when needed."
        answer = QMessageBox.question(
            self,
            "Delete runner",
            f"Delete {path.name}"
            + (f" ({human_size(size)})" if size is not None else "")
            + f"?{extra}\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # a destructive action never defaults to Yes
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.start_delete(path)

    def _confirm_delete_unused(self) -> None:
        if not self._unused:
            return
        names = "\n".join(f"  • {p.name}" for p in self._unused)
        known = [self._sizes[str(p)] for p in self._unused if str(p) in self._sizes]
        size = f" (about {human_size(sum(known))})" if len(known) == len(self._unused) else ""
        answer = QMessageBox.question(
            self,
            "Delete unused runners",
            f"Delete these runners{size}? No game uses them.\n\n{names}"
            "\n\nThe recommended build is kept. This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.start_delete_many(list(self._unused))

    def start_delete_many(self, paths_in: list[Path]) -> None:
        """Delete several unused runners in the background (skips any now in use)."""
        self._ensure_usage()
        todo = [p for p in paths_in if not self._usage.get(str(p))]
        if not todo:
            return
        self.cleanup_button.setEnabled(False)
        self.cleanup_button.setText("Deleting…")
        for button in self._buttons.values():  # no overlapping deletes from the rows
            button.setEnabled(False)
        threading.Thread(target=self._delete_all, args=(todo,), daemon=True).start()

    def _delete_all(self, todo: list[Path]) -> None:
        for path in todo:
            self._delete(path)

    def start_delete(self, path: Path) -> None:
        """Delete ``path`` in the background; refuses a runner a profile uses."""
        self._ensure_usage()
        if self._usage.get(str(path)):
            QMessageBox.information(
                self, "Delete runner", "In use by: " + ", ".join(self._usage[str(path)])
            )
            return
        button = self._buttons.get(str(path))
        if button is not None:
            button.setEnabled(False)
            button.setText("Deleting…")
        threading.Thread(target=self._delete, args=(path,), daemon=True).start()

    def _delete(self, path: Path) -> None:
        try:
            ok = runners.remove(path)
        except OSError:
            ok = False
        try:
            self._worker.deleted.emit(str(path), ok)
        except RuntimeError:
            return

    def _on_deleted(self, key: str, ok: bool) -> None:
        self._sizes.pop(key, None)
        if not ok:
            why = (
                " A game or a tool is using it. Close it first."
                if runneruse.in_use(Path(key))
                else ""
            )
            QMessageBox.warning(self, "Delete runner", f"Could not delete {Path(key).name}.{why}")
        self.reload()


__all__ = ["COLUMNS", "ManageRunnersDialog", "human_size", "status_text"]
