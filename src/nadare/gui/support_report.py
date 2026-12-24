# SPDX-License-Identifier: GPL-3.0-or-later
"""Report preview, unified diagnostic bundle export, and background report generation (#2509)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from ..core import atomicfile, logview, report
from . import i18n, waiting
from .copy_feedback import flash_copied

log = logging.getLogger(__name__)


class _Signals(QObject):
    finished = pyqtSignal(str)


class ReportTask(QRunnable):
    def __init__(self, config: dict, profile: str, config_path=None) -> None:
        super().__init__()
        self.config = config
        self.config_path = config_path
        self.profile = profile
        self.signals = _Signals()

    def run(self) -> None:  # noqa: D102 - QRunnable entry point
        # An exception escaping a pool thread aborts the whole app (PyQt6): answer in the dialog.
        try:
            from .. import doctor
            from ..core.config import Config
            from ..core.report import build_report

            text = build_report(
                self.config,
                profile_name=self.profile,
                doctor_text=doctor.doctor_text(Config(data=self.config)),
                config_path=self.config_path,
            )
        except Exception as exc:  # noqa: BLE001 - a message beats a crash
            log.debug("support report failed", exc_info=True)
            text = (
                f"The report could not be built: {exc}\n\n"
                "Nothing was lost. Please tell us this message, and what you pressed, "
                "where you are getting help."
            )
        with contextlib.suppress(RuntimeError):  # the window may be gone by now
            self.signals.finished.emit(text)


class ReportDialog(QDialog):
    def __init__(
        self,
        parent,
        profile: str,
        *,
        config: Mapping[str, Any] | None = None,
        logs_dir: Path | None = None,
        game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
        config_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.profile = profile
        self._config = config
        self._logs_dir = logs_dir
        self._game_folders = dict(game_folders or {})
        self._config_path = config_path
        self.setWindowTitle("Report a problem")
        self.resize(780, 580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        heading = QLabel(self.windowTitle())
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        self.intro_label = QLabel(
            i18n.tr(
                "Nothing is uploaded. Included: system/GPU info, doctor checks, timeline, "
                "Nadare log and this game's logs. Hidden: your username, home paths, emails, "
                "phone numbers, tokens and other games."
            )
        )
        self.intro_label.setWordWrap(True)
        layout.addWidget(self.intro_label)
        self.text = QPlainTextEdit()
        self.text.setObjectName("Console")  # the readable monospace style the log viewer uses
        self.text.setReadOnly(True)
        self.text.setPlainText("Building report…")
        layout.addWidget(self.text, 1)
        buttons = QHBoxLayout()
        self.bundle_button = QPushButton(i18n.tr("Save diagnostic bundle (.zip)"))
        self.bundle_button.clicked.connect(self._save_bundle)
        buttons.addWidget(self.bundle_button)
        self.copy_button = QPushButton("Copy to clipboard")
        self.copy_button.clicked.connect(self._copy)
        buttons.addWidget(self.copy_button)
        self.save_button = QPushButton("Save as file…")
        self.save_button.clicked.connect(self._save)
        buttons.addWidget(self.save_button)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self._set_ready(False)

    def _set_ready(self, ready: bool) -> None:
        """Copy and Save only once the report is there: never the placeholder."""
        for button in (self.bundle_button, self.copy_button, self.save_button):
            button.setEnabled(ready)

    def set_bundle_context(
        self,
        *,
        config: Mapping[str, Any] | None = None,
        logs_dir: Path | None = None,
        game_folders: Mapping[str, tuple[Path | None, Path | None]] | None = None,
        config_path: Path | None = None,
    ) -> None:
        self._config = config
        self._logs_dir = logs_dir
        self._game_folders = dict(game_folders or {})
        self._config_path = config_path

    def set_report(self, text: str) -> None:
        self.text.setPlainText(text)
        self._set_ready(True)

    def _copy(self) -> None:
        from PyQt6.QtWidgets import QApplication

        QApplication.clipboard().setText(self.text.toPlainText())
        flash_copied(self.copy_button)

    def _save_bundle(self) -> None:
        label = report.shared_game(self.profile) if self.profile else "system"
        suggested = str(Path.home() / f"nadare-diagnostics-{label}-{date.today().isoformat()}.zip")
        path, _ = QFileDialog.getSaveFileName(
            self,
            i18n.tr("Save diagnostic bundle"),
            suggested,
            "Zip files (*.zip);;All files (*)",
        )
        if not path:
            return
        profiles = (
            list((self._config or {}).get("profiles", {}).keys())
            if isinstance(self._config, Mapping)
            else ([self.profile] if self.profile else [])
        )
        write = partial(
            logview.diagnostic_bundle,
            profiles,
            self._logs_dir,
            path,
            profile=self.profile or None,
            redact=True,
            game_folders=self._game_folders,
            report_text=self.text.toPlainText(),
            config=self._config,
            config_path=self._config_path,
        )
        try:
            waiting.run(self, i18n.tr("Saving the logs…"), write)
        except OSError as exc:
            QMessageBox.critical(
                self,
                i18n.tr("Save diagnostic bundle"),
                i18n.tr("Could not save diagnostic bundle: {error}", error=exc),
            )

    def _save(self) -> None:
        label = report.shared_game(self.profile) if self.profile else "system"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save report",
            str(Path.home() / f"nadare-report-{label}-{date.today().isoformat()}.txt"),
            "Text files (*.txt)",
        )
        if not path:
            return
        try:
            # Private from the start: no window where the file exists with the umask's mode.
            atomicfile.write(Path(path), self.text.toPlainText(), mode=0o600)
        except OSError as exc:
            QMessageBox.critical(self, "Save report", f"Could not save report: {exc}")
