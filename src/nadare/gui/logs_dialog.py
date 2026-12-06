# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The in-app log viewer: pick a log, watch the latest run, search and copy."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFontDatabase, QTextCursor
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core import logview, paths, runlog
from . import i18n


def _human_size(size: int) -> str:
    return i18n.format_size(size)


def _when(timestamp: float) -> str:
    return i18n.format_datetime(datetime.fromtimestamp(timestamp))


class LogsDialog(QDialog):
    """Browse Nadare's app log and per-game operation logs."""

    #: Ask for the one-button support report (distro, GPU, doctor, profile, recent logs).
    report_requested = pyqtSignal(str)

    def __init__(
        self,
        profiles: Iterable[str],
        profile: str | None = None,
        operation: str | None = None,
        directory: Path | str | None = None,
        follow: bool = True,
        parent: QWidget | None = None,
        game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Logs")
        #: Each game's (install, prefix): the zip also takes the logs the game wrote there.
        self._game_folders = dict(game_folders or {})
        self.setMinimumSize(720, 440)
        self.resize(900, 560)
        self._profiles = list(profiles)
        self._profile = profile
        self._operation = operation
        self._directory = Path(directory) if directory is not None else paths.logs_dir()
        self._file_text = ""
        #: A last line with no newline yet: shown, but following appends only whole lines.
        self._partial = ""
        self._raw_text = ""
        #: Bytes of the selected file already shown, up to its last complete line (#624).
        self._read_upto = 0
        #: (device, inode) of the file shown, to notice a rotation under the same name.
        self._file_id: tuple[int, int] | None = None
        self._listed: set[str] = set()  # the runs in the list when it was last loaded
        self._stat: tuple[int, int] | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        heading = QLabel("Logs")
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        note = QLabel(
            "Nadare's own log and the logs from each game operation. Copy or save a "
            "run to include it in a bug report; the redaction box hides your username "
            "and file paths first."
        )
        note.setObjectName("Subtitle")
        note.setWordWrap(True)
        layout.addWidget(note)

        content = QHBoxLayout()
        content.setSpacing(12)
        self.files = QListWidget()
        self.files.setObjectName("LogsList")
        self.files.setMinimumWidth(270)
        self.files.setAlternatingRowColors(True)
        content.addWidget(self.files, 1)

        right = QVBoxLayout()
        right.setSpacing(8)
        options = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter lines…")
        self.search.setClearButtonEnabled(True)
        options.addWidget(self.search, 1)
        self.latest_only = QCheckBox("Latest run only")
        self.latest_only.setChecked(True)
        options.addWidget(self.latest_only)
        self.redact_box = QCheckBox("Hide my username and paths")
        self.redact_box.setChecked(True)
        self.redact_box.setToolTip(i18n.tr(logview.REDACT_OFF_HINT))  # i18n: dynamic
        options.addWidget(self.redact_box)
        right.addLayout(options)

        self.view = QPlainTextEdit()
        self.view.setObjectName("LogsView")
        self.view.setObjectName("Console")
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.view.setMaximumBlockCount(200_000)
        self.view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        right.addWidget(self.view, 1)

        buttons = QHBoxLayout()
        self.copy = QPushButton("Copy")
        self.copy.setObjectName("GhostButton")
        self.copy.clicked.connect(self._copy)
        buttons.addWidget(self.copy)
        self.save = QPushButton("Save as…")
        self.save.setObjectName("GhostButton")
        self.save.clicked.connect(self._save_as)
        buttons.addWidget(self.save)
        self.zip_btn = QPushButton("Save all as zip…")
        self.zip_btn.setObjectName("GhostButton")
        self.zip_btn.setToolTip(
            "Every log listed here in one zip to attach to a bug report; the redaction "
            "box decides whether your username and paths are hidden."
        )
        self.zip_btn.clicked.connect(self._save_zip)
        buttons.addWidget(self.zip_btn)
        self.folder = QPushButton("Open folder")
        self.folder.setObjectName("GhostButton")
        self.folder.clicked.connect(self._open_folder)
        buttons.addWidget(self.folder)
        self.report_btn = QPushButton("Get support report")
        self.report_btn.setObjectName("GhostButton")
        self.report_btn.setToolTip(
            "Distro, GPU, doctor checks, this game's settings and its recent logs in one "
            "redacted text, to copy or save. Nothing is uploaded."
        )
        self.report_btn.clicked.connect(self._request_report)
        buttons.addWidget(self.report_btn)
        buttons.addStretch(1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("GhostButton")
        self.refresh_button.clicked.connect(self.refresh)
        buttons.addWidget(self.refresh_button)
        content.addLayout(right, 3)
        layout.addLayout(content, 1)
        layout.addLayout(buttons)
        margins = layout.contentsMargins()
        want_w = max(900, buttons.sizeHint().width() + margins.left() + margins.right())
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            want_w = min(want_w, avail.width())
        self.resize(want_w, 560)

        self.files.currentRowChanged.connect(self._load_selected)
        self.files.currentRowChanged.connect(self._update_folder_hint)
        # Filtering re-reads the whole tail: wait until typing pauses, not every keystroke
        # (#624). Enter filters at once.
        self._search_delay = QTimer(self)
        self._search_delay.setSingleShot(True)
        self._search_delay.setInterval(200)
        self._search_delay.timeout.connect(self._render)
        self.search.textChanged.connect(self._search_delay.start)
        self.search.returnPressed.connect(self._search_now)
        self.latest_only.toggled.connect(self._render)
        self.redact_box.toggled.connect(self._render)

        self._reload_files()
        self.zip_btn.setEnabled(self.files.count() > 0)
        self._load_selected()
        self._update_folder_hint()

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        if follow:
            self._timer.start()

    # ---- file list -----------------------------------------------------------
    def _selected_path(self) -> Path | None:
        item = self.files.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        return Path(value) if value else None

    def _reload_files(self) -> None:
        """Rebuild the list, keeping the current file selected when possible."""
        current = self._selected_path()
        files = logview.list_logs(
            self._profiles, self._directory, profile=self._profile
        )
        self.files.blockSignals(True)
        self.files.clear()
        self._listed = {str(log.path) for log in files}
        for log in files:
            item_text = f"{log.label}   {_human_size(log.size)}  {_when(log.mtime)}"
            self.files.addItem(item_text)
            item = self.files.item(self.files.count() - 1)
            if item is not None:
                item.setData(Qt.ItemDataRole.UserRole, str(log.path))
                item.setToolTip(str(log.path))
        target = -1
        if current is not None:
            for row in range(self.files.count()):
                item = self.files.item(row)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == str(current):
                    target = row
                    break
        if target < 0:
            for row, log in enumerate(files):
                if (
                    self._operation is not None
                    and log.operation == self._operation
                    and (self._profile is None or log.profile == self._profile)
                ):
                    target = row
                    break
        if target < 0 and self.files.count():
            target = 0
        self.files.setCurrentRow(target)
        self.files.blockSignals(False)
        if hasattr(self, "zip_btn"):
            self.zip_btn.setEnabled(bool(files))
        if hasattr(self, "folder"):
            self._update_folder_hint()

    # ---- content -------------------------------------------------------------
    def _load_selected(self, _row: int = -1) -> None:
        path = self._selected_path()
        if path is None:
            self._file_text = ""
            self._partial = ""
            self._stat = None
            self._render()
            return
        text, end_offset, partial_bytes = logview.read_tail_with_size(path)
        try:
            stat = path.stat()
            self._stat = (stat.st_size, stat.st_mtime_ns)
            self._file_id = (stat.st_dev, stat.st_ino)
        except OSError:
            self._stat = None
            self._file_id = None
        # A half-written last line is kept apart, so following can append whole lines; it is
        # still shown, or a crash's last words (no newline) would never be seen (#1875 review).
        cut = text.rfind("\n") + 1
        self._file_text = text[:cut]
        self._partial = text[cut:]
        self._read_upto = max(0, end_offset - partial_bytes)
        self._render()

    def _search_now(self) -> None:
        self._search_delay.stop()
        self._render()

    def _render(self, *_args: object) -> None:
        self._search_delay.stop()  # anything that renders also applies the current search
        text = self._file_text + self._partial
        if self.latest_only.isChecked():
            parts = logview.sessions(text)
            text = parts[-1] if parts else ""
        text = logview.filter_lines(text, self.search.text())
        self._raw_text = text
        shown = logview.redacted(text) if self.redact_box.isChecked() else text
        self.view.setPlainText(shown)

    def current_text(self) -> str:
        """The text currently displayed, redacted when the box is checked."""
        if self.redact_box.isChecked():
            return logview.redacted(self._raw_text)
        return self._raw_text

    def refresh(self) -> None:
        """Re-read the selected file now, picking up anything appended."""
        self._reload_files()
        self._load_selected()

    # ---- buttons -------------------------------------------------------------
    def _request_report(self) -> None:
        name = self._profile or (self._profiles[0] if self._profiles else "")
        self.report_requested.emit(name)

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.current_text())

    def _save_as(self) -> None:
        path = self._selected_path()
        # A copy's name, in the home folder: what is saved is the filtered, redacted view, and
        # suggesting the source log's own path would invite overwriting the real log (#892).
        stem, suffix = (path.stem, path.suffix) if path is not None else ("nadare", ".log")
        suggested = str(Path.home() / f"{stem}-saved{suffix or '.log'}")
        name, _filter = QFileDialog.getSaveFileName(
            self, "Save log", suggested, "Log files (*.log *.txt);;All files (*)"
        )
        if not name:
            return
        try:
            _write_private(Path(name), self.current_text())
        except OSError as exc:
            # A full disk or a vanished drive must not escape the slot and abort the launcher.
            QMessageBox.warning(self, "Save log", f"Could not save the log: {exc}")

    def _save_zip(self) -> None:
        suggested = str(Path.home() / f"nadare-logs-{datetime.now():%Y%m%d-%H%M}.zip")
        name, _filter = QFileDialog.getSaveFileName(
            self, "Save logs as zip", suggested, "Zip files (*.zip);;All files (*)"
        )
        if not name:
            return
        try:
            logview.bundle(
                self._profiles,
                self._directory,
                name,
                profile=self._profile,
                redact=self.redact_box.isChecked(),
                game_folders=self._game_folders,
            )
        except OSError as exc:
            QMessageBox.warning(self, "Save logs as zip", f"Could not save the zip: {exc}")

    def folder_to_open(self) -> Path:
        """The game's own log folder, else the selected log's folder, else the logs folder (#1875).

        Never a folder that does not exist: a game with no runs yet opens the logs folder.
        """
        if self._profile:
            own = self._directory / runlog.game_id(self._profile)
            if own.is_dir():
                return own
        path = self._selected_path()
        if path is not None and path.parent.is_dir():
            return path.parent
        return self._directory

    def _update_folder_hint(self) -> None:
        self.folder.setToolTip(f"Open {self.folder_to_open()} in your file manager")

    def _open_folder(self) -> None:
        target = self.folder_to_open()
        if not target.is_dir():
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError:
                return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _newer_run(self, path: Path) -> Path | None:
        """A later run of the same operation in the same game folder, if one has started."""
        operation = runlog.operation_of(path)
        if operation is None or operation == "background":
            return None
        mine = runlog.run_order(path)
        try:
            siblings = list(path.parent.iterdir())
        except OSError:
            return None
        # Only a run that started after the list was loaded: an older run the user picked
        # on purpose stays selected (it used to jump back to the newest every second).
        later = [
            p
            for p in siblings
            if runlog.operation_of(p) == operation
            and runlog.run_order(p) > mine
            and str(p) not in self._listed
        ]
        return max(later, key=runlog.run_order) if later else None

    def _select_path(self, path: Path) -> None:
        for row in range(self.files.count()):
            item = self.files.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == str(path):
                self.files.setCurrentRow(row)
                return

    # ---- follow mode ---------------------------------------------------------
    def _tick(self) -> None:
        path = self._selected_path()
        if path is None:
            self.refresh()
            return
        try:
            stat = path.stat()
        except OSError:
            self.refresh()
            return
        newer = self._newer_run(path)
        if newer is not None:  # the next run of this operation has started: follow it
            self._reload_files()
            self._select_path(newer)
            return
        if getattr(self, "_file_id", None) not in (None, (stat.st_dev, stat.st_ino)):
            # Rotated: the same name is a new file now, read it from the start (#1207 b185).
            self._load_selected()
            return
        if self._stat == (stat.st_size, stat.st_mtime_ns):
            return
        scrollbar = self.view.verticalScrollBar()
        was_at_bottom = scrollbar.value() >= scrollbar.maximum() - 4
        if not self._append_new(path, stat.st_size, stat.st_mtime_ns):
            self._load_selected()
        if was_at_bottom:
            scrollbar.setValue(scrollbar.maximum())

    #: Grown by more than this, or held past twice the tail size: read the tail again instead.
    _APPEND_LIMIT = 512 * 1024

    def _append_new(self, path: Path, size: int, mtime_ns: int) -> bool:
        """Show only what was appended since the last tick; ``False`` asks for a full reload.

        Re-reading, filtering and masking the whole tail every second froze the window during
        long installs (#624); the new lines get the same filter and redaction on their own.
        """
        grown = size - self._read_upto
        if grown < 0 or grown > self._APPEND_LIMIT:
            return False  # rotated, truncated or a big burst
        if self._partial and grown:
            return False  # the shown half line grew: render it again whole
        if len(self._file_text) > 2 * self._APPEND_LIMIT:
            return False  # keep the in-memory text to about the tail read_tail would give
        try:
            with path.open("rb") as handle:
                handle.seek(self._read_upto)
                data = handle.read(grown)
        except OSError:
            return False
        self._stat = (size, mtime_ns)
        end = data.rfind(b"\n") + 1
        if end == 0:
            return True  # only a half-written line so far
        new = data[:end].decode("utf-8", errors="replace")
        if self.latest_only.isChecked() and logview.has_session_header(new):
            return False  # a new run started: show just that run
        self._read_upto += end
        self._file_text += new
        kept = logview.filter_lines(new, self.search.text())
        self._raw_text += kept
        if kept:
            shown = logview.redacted(kept) if self.redact_box.isChecked() else kept
            cursor = QTextCursor(self.view.document())  # not the user's cursor or selection
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(shown)
        return True


__all__ = ["LogsDialog"]


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` readable by the user only: even redacted, a log says what they ran."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)
