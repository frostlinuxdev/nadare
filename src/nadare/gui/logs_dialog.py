# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-game timeline Logs dialog: collapsible runs, filters, live follow and copy (#2508)."""

from __future__ import annotations

import html as _html
import logging
import os
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from functools import partial
from pathlib import Path

from PyQt6.QtCore import QItemSelection, QItemSelectionModel, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QDesktopServices, QFont, QFontDatabase
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import logfmt, logview, paths, report, runlog, timeline
from . import i18n, waiting
from .copy_feedback import flash_copied
from .library_cards import FlowLayout
from .theme import (
    ACCENT,
    ACCENT_HI,
    BAD,
    BORDER,
    CONSOLE_BG,
    DIM,
    INFO,
    MUTED,
    PANEL_2,
    TEXT,
    TEXT_SOFT,
    WARN,
)

_BADGE_META: dict[str, tuple[str, str]] = {
    "running": ("● Running", ACCENT_HI),
    "failed": ("✕ Failed", BAD),
    "ok": ("✓ Finished", ACCENT),
    "interrupted": ("⚠ Interrupted", WARN),
    "cancelled": ("⊘ Cancelled", MUTED),
}

_ROLE_KIND = Qt.ItemDataRole.UserRole
_ROLE_KEY = Qt.ItemDataRole.UserRole + 1
_ROLE_RAW = Qt.ItemDataRole.UserRole + 2
_ROLE_PATH = Qt.ItemDataRole.UserRole + 3
_ROLE_ATT_GAME = Qt.ItemDataRole.UserRole + 4
_ROLE_LOADED = Qt.ItemDataRole.UserRole + 5

_SCOPE_APP = "__nadare_app__"
_SCOPE_ALL = "__all_games__"


def _human_size(size: int) -> str:
    return i18n.format_size(size)


def _when(timestamp: float) -> str:
    return i18n.format_datetime(datetime.fromtimestamp(timestamp))


def _badge_label(status: str) -> tuple[str, str]:
    label, color = _BADGE_META.get(status, ("✓ Finished", ACCENT))
    return i18n.tr(label), color  # i18n: dynamic


def _may_show_error(run: timeline.TimelineRun, levels: set[str]) -> bool:
    """Cheap guess whether a run not built yet holds an error line to jump to (#2571)."""
    return "error" in levels and any(ev.level == "error" for ev in run.events)


def _run_key(run: timeline.TimelineRun) -> str:
    return f"{run.path}|{run.run_id or ''}|{run.started.isoformat()}"


def _status_strip_html(run: timeline.TimelineRun | None) -> str:
    """Format the status strip above the timeline tree for the active/latest run."""
    if run is None:
        empty = _html.escape(i18n.tr("No logs recorded yet."))
        return f'<span style="color:{MUTED};">{empty}</span>'
    badge_text, color = _badge_label(run.status)
    local_start = run.started.astimezone().replace(tzinfo=None)
    when_txt = logfmt.format_when(local_start)
    dur_txt = logfmt.format_duration(run.duration_secs, running=(run.status == "running"))
    parts = [
        f'<span style="color:{color};">{_html.escape(badge_text)}</span>',
        _html.escape(logfmt.operation_label(run.op)),
    ]
    if run.status == "running":
        age = logfmt.format_age(local_start)
        hm = local_start.strftime("%H:%M")
        parts.append(_html.escape(f"started {hm} ({age})" if age else f"started {hm}"))
        parts.append(
            f'<span style="color:{MUTED};">{_html.escape(i18n.tr("updating live"))}</span>'
        )
    elif run.status == "failed":
        if dur_txt:
            parts.append(_html.escape(f"{when_txt}, after {dur_txt}"))
        else:
            parts.append(_html.escape(when_txt))
        reason = run.failure_reason or run.note
        if reason:
            parts.append(f'<span style="color:{BAD};">{_html.escape(reason)}</span>')
    else:
        if when_txt:
            parts.append(_html.escape(when_txt))
        if dur_txt:
            parts.append(_html.escape(dur_txt))
        if run.note:
            note_color = WARN if run.status == "interrupted" else MUTED
            parts.append(f'<span style="color:{note_color};">{_html.escape(run.note)}</span>')
    return " · ".join(parts)


def _format_run_header(run: timeline.TimelineRun, *, show_profile: bool) -> str:
    badge_text, _ = _badge_label(run.status)
    local_start = run.started.astimezone().replace(tzinfo=None)
    when_txt = logfmt.format_when(local_start)
    dur_txt = logfmt.format_duration(run.duration_secs, running=(run.status == "running"))
    op_txt = logfmt.operation_label(run.op)
    if show_profile and run.profile:
        op_txt = f"{run.profile} · {op_txt}"
    bits = [f"{badge_text}   {op_txt}", when_txt]
    if dur_txt:
        bits.append(dur_txt)
    # Flatpak and AppImage tell two copies of the game apart; a code checkout is not news (#2508).
    if run.build and run.build.lower() != "source":
        bits.append(run.build)
    if run.error_count > 0:
        noun = "error" if run.error_count == 1 else "errors"
        bits.append(f"{run.error_count} {noun}")
    if run.status == "failed" and run.failure_reason:
        bits.append(run.failure_reason)
    elif run.status == "interrupted":
        bits.append("Ended unexpectedly")
    return " · ".join(b for b in bits if b)


def _format_event_line(ev: timeline.TimelineEvent, *, redact: bool) -> tuple[str, str, str]:
    """Return ``(display_line, raw_line, hex_color)`` for one timeline event."""
    msg = report.redact_for_share(ev.msg) if redact else ev.msg
    raw = report.redact_for_share(ev.raw or ev.msg) if redact else (ev.raw or ev.msg)
    hms = ev.ts.astimezone().strftime("%H:%M:%S")
    if ev.kind == "step":
        tag, color = "STEP  ", INFO
    elif ev.kind == "run_end":
        tag = "END   "
        color = BAD if ev.level == "error" else ACCENT
    elif ev.level == "error":
        tag, color = "ERROR ", BAD
    elif ev.level == "warn":
        tag, color = "WARN  ", WARN
    elif ev.source.startswith("nadare"):
        tag, color = "NADARE", ACCENT_HI
    elif ev.kind == "progress":
        tag, color = "PROG  ", MUTED
    elif ev.is_wine_noise:
        tag, color = "WINE  ", DIM
    else:
        tag, color = "      ", TEXT_SOFT
    return f"{hms}  {tag}  {msg}", raw, color


#: A line in the tree: its key or text, and how many earlier siblings have the same one.
type _Name = tuple[str, int]


class LogsDialog(QDialog):
    """Per-game unified chronological timeline viewer (#2508)."""

    #: Ask for the support report (distro, GPU, doctor, profile, recent logs).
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
        self.setWindowTitle(i18n.tr("Logs"))
        self._game_folders = dict(game_folders or {})
        self.setMinimumSize(720, 440)
        self.resize(1100, 660)
        self._profiles = list(profiles)
        self._profile = profile
        self._operation = operation
        self._directory = Path(directory) if directory is not None else paths.logs_dir()
        self._scope: str = profile if profile is not None else _SCOPE_ALL
        self._mode = "summary"
        self._timeline = timeline.GameTimeline(profile=profile, runs=(), orphan_events=())
        # A leaf, or a run item not built yet whose lines hold an error (#2571).
        self._error_items: list[QTreeWidgetItem] = []
        self._error_cursor = 0
        self._file_sigs: dict[str, tuple[int, int, int, int]] = {}
        # Parsed runs per log file, kept between refreshes (#2571).
        self._parse_cache: dict[str, tuple[tuple[int, int, int], list[timeline.TimelineRun]]] = {}
        # Runs shown collapsed are built only when expanded, copied or jumped into (#2571).
        self._unbuilt_runs: dict[str, timeline.TimelineRun] = {}
        self._follow = follow
        self._filters: tuple[set[str], set[str], str, bool] = (set(), set(), "", True)
        self._initialized_expansion = False
        self._expanded_runs: set[str] = set()
        self._expanded_groups: set[str] = set()
        self._mono_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self._run_font = QFont(self.font())
        self._run_font.setBold(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)

        title_text = f"{i18n.tr('Logs')} · {profile}" if profile else i18n.tr("Logs")
        self._heading = QLabel(title_text)
        self._heading.setObjectName("Title")
        self._heading.setWordWrap(True)
        layout.addWidget(self._heading)

        note = QLabel(
            i18n.tr(
                "Everything Nadare did for this game, newest first. Your username and folders "
                "are hidden when you copy or save."
            )
            if profile
            else i18n.tr(
                "Nadare's own log and the logs from each game operation, newest first. Your "
                "username and folders are hidden when you copy or save."
            )
        )
        note.setObjectName("Subtitle")
        note.setWordWrap(True)
        layout.addWidget(note)

        # Status strip matching #2516 look.
        self.status_strip = QLabel("")
        self.status_strip.setTextFormat(Qt.TextFormat.RichText)
        self.status_strip.setWordWrap(True)
        self.status_strip.setStyleSheet(
            f"border:1px solid {BORDER}; border-radius:8px; padding:8px 12px; color:{TEXT};"
        )
        layout.addWidget(self.status_strip)

        # Row 1: scope selector, Summary/Detailed mode, search, Jump to error.
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.scope_combo = QComboBox()
        self.scope_combo.setAccessibleName(i18n.tr("Which logs to show"))
        self._populate_scopes()
        self.scope_combo.currentIndexChanged.connect(self._on_scope_changed)
        row1.addWidget(self.scope_combo)

        self.mode_summary_btn = QPushButton(i18n.tr("Summary"))
        self.mode_summary_btn.setObjectName("GhostButton")
        self.mode_summary_btn.setCheckable(True)
        self.mode_summary_btn.setChecked(True)
        self.mode_summary_btn.clicked.connect(lambda: self._set_mode("summary"))
        row1.addWidget(self.mode_summary_btn)

        self.mode_detailed_btn = QPushButton(i18n.tr("Detailed"))
        self.mode_detailed_btn.setObjectName("GhostButton")
        self.mode_detailed_btn.setCheckable(True)
        self.mode_detailed_btn.clicked.connect(lambda: self._set_mode("detailed"))
        row1.addWidget(self.mode_detailed_btn)

        self.search = QLineEdit()
        self.search.setPlaceholderText(i18n.tr("Search…"))
        self.search.setAccessibleName(i18n.tr("Search the log"))
        self.search.setClearButtonEnabled(True)
        row1.addWidget(self.search, 1)

        self.jump_error_btn = QPushButton(i18n.tr("Jump to error"))
        self.jump_error_btn.setObjectName("GhostButton")
        self.jump_error_btn.clicked.connect(self._jump_to_error)
        row1.addWidget(self.jump_error_btn)
        layout.addLayout(row1)

        # Row 2: level chips, source chips, verbose toggle (Detailed only), redact box.
        row2 = FlowLayout(spacing=6)
        self.level_chips: dict[str, QPushButton] = {}
        for key, label in (
            ("error", i18n.tr("Errors")),
            ("warn", i18n.tr("Warnings")),
            ("info", i18n.tr("Info")),
        ):
            btn = QPushButton(label)
            btn.setObjectName("GhostButton")
            btn.setCheckable(True)
            btn.setChecked(True)
            btn.toggled.connect(self._on_filter_toggled)
            self.level_chips[key] = btn
            row2.addWidget(btn)

        self.source_chips: dict[str, QPushButton] = {}
        for key, label, default_on in (
            ("nadare", i18n.tr("Nadare"), True),
            ("wine", i18n.tr("Wine/DXVK"), True),
            ("game", i18n.tr("Game logs"), True),
            ("bg", i18n.tr("Background"), False),
        ):
            btn = QPushButton(label)
            btn.setObjectName("GhostButton")
            btn.setCheckable(True)
            btn.setChecked(default_on)
            btn.toggled.connect(self._on_filter_toggled)
            self.source_chips[key] = btn
            row2.addWidget(btn)

        self.verbose_box = QCheckBox(i18n.tr("Verbose logging"))
        self.verbose_box.setChecked(logging.getLogger("nadare").level <= logging.DEBUG)
        self.verbose_box.setVisible(False)
        self.verbose_box.toggled.connect(self._on_verbose_toggled)
        row2.addWidget(self.verbose_box)

        self.redact_box = QCheckBox(i18n.tr("Hide my username and paths"))
        self.redact_box.setChecked(True)
        self.redact_box.setToolTip(i18n.tr(logview.REDACT_OFF_HINT))  # i18n: dynamic
        self.redact_box.toggled.connect(self._render)
        row2.addWidget(self.redact_box)
        layout.addLayout(row2)

        # Single-pane timeline tree (lines wrap, no horizontal scrollbar).
        self.tree = QTreeWidget()
        self.tree.setObjectName("Console")
        self.tree.setHeaderHidden(True)
        self.tree.setWordWrap(True)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setIndentation(18)
        self.tree.setStyleSheet(
            f"QTreeWidget {{ background:{CONSOLE_BG}; border:1px solid {BORDER}; "
            f"border-radius:8px; padding:4px; }} "
            f"QTreeWidget::item {{ padding:3px 4px; }}"
        )
        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.itemCollapsed.connect(self._on_item_collapsed)
        self.tree.currentItemChanged.connect(self._on_current_item_changed)
        self.view = self.tree  # alias for layout checks
        layout.addWidget(self.tree, 1)

        # Bottom action buttons.
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.copy = QPushButton(i18n.tr("Copy"))
        self.copy.setObjectName("GhostButton")
        self.copy.clicked.connect(self._copy)
        buttons.addWidget(self.copy)

        self.zip_btn = QPushButton(i18n.tr("Save bundle (.zip)"))
        self.zip_btn.setObjectName("GhostButton")
        self.zip_btn.setToolTip(
            i18n.tr(
                "Every log listed here in one zip to attach to a bug report; the redaction "
                "box decides whether your username and paths are hidden."
            )
        )
        self.zip_btn.clicked.connect(self._save_zip)
        buttons.addWidget(self.zip_btn)

        self.report_btn = QPushButton(i18n.tr("Report a problem"))
        self.report_btn.setObjectName("GhostButton")
        self.report_btn.setToolTip(
            i18n.tr(
                "Distro, GPU, doctor checks, this game's settings and its recent logs in one "
                "redacted text, to copy or save. Nothing is uploaded."
            )
        )
        self.report_btn.clicked.connect(self._request_report)
        buttons.addWidget(self.report_btn)

        self.folder = QPushButton(i18n.tr("Open folder"))
        self.folder.setObjectName("GhostButton")
        self.folder.clicked.connect(self._open_folder)
        buttons.addWidget(self.folder)

        buttons.addStretch(1)
        self.refresh_button = QPushButton(i18n.tr("Refresh"))
        self.refresh_button.setObjectName("GhostButton")
        self.refresh_button.clicked.connect(self.refresh)
        buttons.addWidget(self.refresh_button)
        layout.addLayout(buttons)

        margins = layout.contentsMargins()
        want_w = max(960, buttons.sizeHint().width() + margins.left() + margins.right())
        want_h = 620
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            want_w = min(want_w, avail.width())
            want_h = min(want_h, avail.height())
        self.resize(want_w, want_h)

        # Debounced search (200 ms); Enter filters immediately.
        self._search_delay = QTimer(self)
        self._search_delay.setSingleShot(True)
        self._search_delay.setInterval(200)
        self._search_delay.timeout.connect(self._render)
        self.search.textChanged.connect(self._search_delay.start)
        self.search.returnPressed.connect(self._search_now)

        self._style_chips()
        self._load_selected()
        self._update_folder_hint()

        self._timer = QTimer(self)
        # One shot, restarted after each refresh: a refresh that overran the interval must not
        # start the next one at once and starve the window (#2571).
        self._timer.setSingleShot(True)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._tick)
        if follow:
            self._timer.start()

    # ---- scope & filter controls ---------------------------------------------
    def _populate_scopes(self) -> None:
        self.scope_combo.blockSignals(True)
        self.scope_combo.clear()
        seen: set[str] = set()
        if self._profile:
            self.scope_combo.addItem(self._profile, self._profile)
            seen.add(self._profile)
        for name in self._profiles:
            if name not in seen:
                self.scope_combo.addItem(name, name)
                seen.add(name)
        self.scope_combo.addItem(i18n.tr("Nadare (app)"), _SCOPE_APP)
        self.scope_combo.addItem(i18n.tr("All games"), _SCOPE_ALL)
        for idx in range(self.scope_combo.count()):
            if self.scope_combo.itemData(idx) == self._scope:
                self.scope_combo.setCurrentIndex(idx)
                break
        self.scope_combo.blockSignals(False)

    def _on_scope_changed(self, _index: int) -> None:
        data = self.scope_combo.currentData()
        self._scope = str(data) if data else _SCOPE_ALL
        self._profile = None if self._scope in {_SCOPE_APP, _SCOPE_ALL} else self._scope
        title_text = (
            f"{i18n.tr('Logs')} · {self._profile}" if self._profile else i18n.tr("Logs")
        )
        self._heading.setText(title_text)
        self._initialized_expansion = False
        self._expanded_runs.clear()
        self._expanded_groups.clear()
        self._load_selected()
        self._update_folder_hint()

    def _set_mode(self, mode: str) -> None:
        self._mode = "detailed" if mode == "detailed" else "summary"
        self.mode_summary_btn.setChecked(self._mode == "summary")
        self.mode_detailed_btn.setChecked(self._mode == "detailed")
        self.verbose_box.setVisible(self._mode == "detailed")
        self._style_chips()
        self._render()

    def _on_filter_toggled(self, _checked: bool) -> None:
        self._style_chips()
        self._render()

    def _on_verbose_toggled(self, checked: bool) -> None:
        logging.getLogger("nadare").setLevel(logging.DEBUG if checked else logging.INFO)

    def _style_chips(self) -> None:
        active_css = f"color:{ACCENT_HI}; border:1px solid {ACCENT};"
        self.mode_summary_btn.setStyleSheet(active_css if self._mode == "summary" else "")
        self.mode_detailed_btn.setStyleSheet(active_css if self._mode == "detailed" else "")
        for btn in (*self.level_chips.values(), *self.source_chips.values()):
            btn.setStyleSheet(active_css if btn.isChecked() else "")

    def _active_levels(self) -> set[str]:
        lvls = {k for k, btn in self.level_chips.items() if btn.isChecked()}
        if self._mode == "detailed" and "info" in lvls:
            lvls.add("debug")
        return lvls

    def _active_sources(self) -> set[str]:
        srcs = {k for k, btn in self.source_chips.items() if btn.isChecked()}
        srcs.add("system")
        return srcs

    # ---- loading & rendering -------------------------------------------------
    def _scan_signatures(self) -> dict[str, tuple[int, int, int, int]]:
        files = logview.list_logs(self._profiles, self._directory, profile=self._profile)
        sigs: dict[str, tuple[int, int, int, int]] = {}
        for lf in files:
            try:
                st = lf.path.stat()
                sigs[str(lf.path)] = (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)
            except OSError:
                continue
        app_path = self._directory / "nadare.log"
        if app_path.is_file():
            try:
                st = app_path.stat()
                sigs[str(app_path)] = (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)
            except OSError:
                pass
        return sigs

    def _load_selected(self, _row: int = -1) -> None:
        """Build the timeline from disk and render the tree."""
        self._file_sigs = self._scan_signatures()
        if self._scope == _SCOPE_APP:
            orphans = timeline.parse_app_log(self._directory, profile=None)
            self._timeline = timeline.GameTimeline(
                profile=None, runs=(), orphan_events=tuple(orphans)
            )
        else:
            self._timeline = timeline.build_timeline(
                self._profiles,
                self._directory,
                profile=self._profile,
                game_folders=self._game_folders,
                include_app_log=True,
                include_system=True,
                cache=self._parse_cache,
            )
        has_any = bool(self._timeline.runs or self._timeline.orphan_events)
        if hasattr(self, "zip_btn"):
            self.zip_btn.setEnabled(has_any)
        self._render()

    def _search_now(self) -> None:
        self._search_delay.stop()
        self._render()

    def _render(self, *_args: object) -> None:
        self._search_delay.stop()
        self._capture_expanded_state()
        redact = self.redact_box.isChecked()
        query = self.search.text()
        if query:
            # Keep debounce parity with logview.filter_lines.
            logview.filter_lines("", query)
        levels = self._active_levels()
        sources = self._active_sources()
        show_bg = self.source_chips["bg"].isChecked()
        show_profile = self._profile is None

        runs = [
            r
            for r in self._timeline.runs
            if r.op != "background" or show_bg or r.status == "failed"
        ]
        if self._operation and not self._initialized_expansion:
            # Prefer matching operation first when opened for a specific op.
            matching = [r for r in runs if r.op == self._operation]
            others = [r for r in runs if r.op != self._operation]
            runs = matching + others

        if not self._initialized_expansion and runs:
            self._expanded_runs.add(_run_key(runs[0]))
            for r in runs:
                if r.status == "failed":
                    self._expanded_runs.add(_run_key(r))
                    break
            self._initialized_expansion = True

        marked = self._marked_lines()
        self.tree.blockSignals(True)
        self.tree.clear()
        self._error_items = []
        self._error_cursor = 0
        self._unbuilt_runs = {}
        self._filters = (levels, sources, query, redact)

        for run in runs:
            rkey = _run_key(run)
            header_text = _format_run_header(run, show_profile=show_profile)
            if redact:
                header_text = report.redact_for_share(header_text)
            run_item = QTreeWidgetItem([header_text])
            run_item.setFont(0, self._run_font)
            _, badge_color = _badge_label(run.status)
            run_item.setForeground(0, QBrush(QColor(badge_color)))
            run_item.setBackground(0, QBrush(QColor(PANEL_2)))
            run_item.setData(0, _ROLE_KIND, "run")
            run_item.setData(0, _ROLE_KEY, rkey)
            run_item.setData(0, _ROLE_RAW, header_text)
            if run.path is not None:
                run_item.setData(0, _ROLE_PATH, str(run.path))
                run_item.setToolTip(0, str(run.path))

            if rkey in self._expanded_runs:
                self._populate_run_children(
                    run_item, run, levels=levels, sources=sources, query=query, redact=redact
                )
                run_item.setData(0, _ROLE_LOADED, True)
            else:
                # Built on expand: a long history holds tens of thousands of lines (#2571).
                run_item.setData(0, _ROLE_LOADED, False)
                run_item.setChildIndicatorPolicy(
                    QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator
                )
                self._unbuilt_runs[rkey] = run
                if _may_show_error(run, levels):
                    self._error_items.append(run_item)
            self.tree.addTopLevelItem(run_item)
            run_item.setExpanded(rkey in self._expanded_runs)

        # Orphan events (out-of-run nadare.log lines, unattached game logs, system logs).
        visible_orphans = timeline.filter_timeline_events(
            self._timeline.orphan_events,
            mode=self._mode,
            levels=levels,
            sources=sources,
            query=query,
        )
        if visible_orphans:
            sec_title = (
                i18n.tr("Nadare (app log)")
                if self._scope == _SCOPE_APP
                else i18n.tr("Other events & logs")
            )
            orphan_key = f"orphans:{self._scope}"
            sec_item = QTreeWidgetItem([sec_title])
            sec_item.setFont(0, self._run_font)
            sec_item.setForeground(0, QBrush(QColor(ACCENT_HI)))
            sec_item.setBackground(0, QBrush(QColor(PANEL_2)))
            sec_item.setData(0, _ROLE_KIND, "orphans")
            sec_item.setData(0, _ROLE_KEY, orphan_key)
            sec_item.setData(0, _ROLE_RAW, sec_title)
            app_log_file = self._directory / "nadare.log"
            if self._scope == _SCOPE_APP or app_log_file.is_file():
                sec_item.setData(0, _ROLE_PATH, str(app_log_file))
            self._append_event_items(sec_item, visible_orphans, redact=redact)
            self.tree.addTopLevelItem(sec_item)
            sec_item.setExpanded(
                self._scope == _SCOPE_APP or orphan_key in self._expanded_runs or not runs
            )

        self.tree.blockSignals(False)
        self.status_strip.setText(_status_strip_html(runs[0] if runs else None))
        self.jump_error_btn.setEnabled(bool(self._error_items))
        self._mark_lines(*marked)

    def _children_by_name(self, parent: QTreeWidgetItem) -> Iterator[tuple[_Name, QTreeWidgetItem]]:
        """Each child with a name that a rebuilt tree gives the same line: its key or text, and
        how many lines before it have the same one."""
        seen: Counter[str] = Counter()
        for idx in range(parent.childCount()):
            child = parent.child(idx)
            if child is None:
                continue
            text = str(child.data(0, _ROLE_KEY) or child.data(0, _ROLE_RAW) or "")
            yield (text, seen[text]), child
            seen[text] += 1

    def _marked_lines(self) -> tuple[set[tuple[_Name, ...]], tuple[_Name, ...] | None]:
        """The selected lines and the current one, by name, to find them after a rebuild."""
        current = self.tree.currentItem()
        items = self.tree.selectedItems()
        wanted = [*items, current] if current is not None else items
        root = self.tree.invisibleRootItem()
        # The names below each parent, by the parent's own name: worked out once per parent.
        below: dict[tuple[_Name, ...], list[_Name]] = {}

        def name(item: QTreeWidgetItem) -> tuple[_Name, ...]:
            parent = item.parent()
            above = () if parent is None else name(parent)
            holder = root if parent is None else parent
            if above not in below:
                below[above] = [key for key, _child in self._children_by_name(holder)]
            return (*above, below[above][holder.indexOfChild(item)])

        named = [name(item) for item in wanted]
        return set(named[: len(items)]), named[-1] if current is not None else None

    def _mark_lines(
        self, selected: set[tuple[_Name, ...]], current: tuple[_Name, ...] | None
    ) -> None:
        """Select those lines again where they are still shown; the view does not move."""
        wanted = selected | ({current} if current is not None else set())
        if not wanted:
            return
        above = {path[:depth] for path in wanted for depth in range(1, len(path))}

        now: QTreeWidgetItem | None = None
        selection = QItemSelection()

        def walk(parent: QTreeWidgetItem, path: tuple[_Name, ...]) -> None:
            # One range per stretch of selected lines: selecting tens of thousands one by one
            # took over a minute.
            nonlocal now
            first = last = None
            for key, child in self._children_by_name(parent):
                here = (*path, key)
                if here == current:
                    now = child
                if here in selected:
                    first, last = first or child, child
                elif first is not None:
                    selection.select(
                        self.tree.indexFromItem(first), self.tree.indexFromItem(last)
                    )
                    first = None
                if here in above:
                    walk(child, here)
            if first is not None:
                selection.select(self.tree.indexFromItem(first), self.tree.indexFromItem(last))

        walk(self.tree.invisibleRootItem(), ())
        if now is not None:
            self.tree.setAutoScroll(False)
            self.tree.setCurrentItem(now, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            self.tree.setAutoScroll(True)
            if now in self._error_items:
                self._error_cursor = self._error_items.index(now) + 1
        model = self.tree.selectionModel()
        if model is not None and not selection.isEmpty():
            model.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    def _ensure_run_built(self, run_item: QTreeWidgetItem) -> None:
        """Build the lines of a run shown collapsed, keeping Jump to error in order (#2571)."""
        if run_item.data(0, _ROLE_KIND) != "run" or run_item.data(0, _ROLE_LOADED) is not False:
            return
        run = self._unbuilt_runs.pop(str(run_item.data(0, _ROLE_KEY)), None)
        run_item.setData(0, _ROLE_LOADED, True)
        run_item.setChildIndicatorPolicy(
            QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicatorWhenChildless
        )
        if run is None:
            return
        levels, sources, query, redact = self._filters
        start = len(self._error_items)
        self._populate_run_children(
            run_item, run, levels=levels, sources=sources, query=query, redact=redact
        )
        leaves = self._error_items[start:]
        del self._error_items[start:]
        try:
            at = self._error_items.index(run_item)
        except ValueError:
            return
        self._error_items[at : at + 1] = leaves
        if self._error_cursor > at:
            self._error_cursor += len(leaves) - 1
        self.jump_error_btn.setEnabled(bool(self._error_items))

    def _populate_run_children(
        self,
        run_item: QTreeWidgetItem,
        run: timeline.TimelineRun,
        *,
        levels: set[str],
        sources: set[str],
        query: str,
        redact: bool,
    ) -> None:
        visible = timeline.filter_timeline_events(
            run.events,
            mode=self._mode,
            levels=levels,
            sources=sources,
            query=query,
        )
        self._append_event_items(run_item, visible, redact=redact)

        if "game" in sources:
            for att in run.attachments:
                if query and query.lower() not in att.msg.lower():
                    continue
                self._add_attachment_item(run_item, att, redact=redact)

        if run.status == "running" and not query:
            state_item = QTreeWidgetItem(["--- STILL RUNNING (updating live) ---"])
            state_item.setFont(0, self._mono_font)
            state_item.setForeground(0, QBrush(QColor(ACCENT_HI)))
            state_item.setData(0, _ROLE_KIND, "state")
            state_item.setData(0, _ROLE_RAW, "--- [state: STILL RUNNING] ---")
            run_item.addChild(state_item)
        elif run.status == "interrupted" and not query:
            state_item = QTreeWidgetItem(
                ["--- INTERRUPTED (no [end] line; process exited or was killed) ---"]
            )
            state_item.setFont(0, self._mono_font)
            state_item.setForeground(0, QBrush(QColor(WARN)))
            state_item.setData(0, _ROLE_KIND, "state")
            state_item.setData(0, _ROLE_RAW, "--- [state: INTERRUPTED] ---")
            run_item.addChild(state_item)

    def _append_event_items(
        self,
        parent: QTreeWidgetItem,
        events_list: list[timeline.TimelineEvent],
        *,
        redact: bool,
    ) -> None:
        for item in timeline.collapse_events(events_list):
            if isinstance(item, timeline.EventGroup):
                summary = report.redact_for_share(item.summary) if redact else item.summary
                hms = item.ts.astimezone().strftime("%H:%M:%S")
                grp = QTreeWidgetItem([f"{hms}  ▸ {summary}"])
                grp.setFont(0, self._mono_font)
                grp.setForeground(0, QBrush(QColor(MUTED)))
                grp.setData(0, _ROLE_KIND, "group")
                grp.setData(0, _ROLE_KEY, item.group_id)
                grp.setData(0, _ROLE_RAW, summary)
                for ev in item.events:
                    self._add_event_leaf(grp, ev, redact=redact)
                parent.addChild(grp)
                grp.setExpanded(item.group_id in self._expanded_groups)
            elif item.kind == "attachment":
                self._add_attachment_item(parent, item, redact=redact)
            else:
                self._add_event_leaf(parent, item, redact=redact)

    def _add_event_leaf(
        self, parent: QTreeWidgetItem, ev: timeline.TimelineEvent, *, redact: bool
    ) -> QTreeWidgetItem:
        disp, raw, color = _format_event_line(ev, redact=redact)
        child = QTreeWidgetItem([disp])
        child.setFont(0, self._mono_font)
        child.setForeground(0, QBrush(QColor(color)))
        child.setData(0, _ROLE_KIND, "event")
        child.setData(0, _ROLE_RAW, raw)
        parent.addChild(child)
        if ev.level == "error":
            self._error_items.append(child)
        return child

    def _add_attachment_item(
        self, parent: QTreeWidgetItem, att: timeline.TimelineEvent, *, redact: bool
    ) -> QTreeWidgetItem:
        label = att.shared_label(att.msg) if redact else att.msg
        hms = att.ts.astimezone().strftime("%H:%M:%S")
        node = QTreeWidgetItem([f"{hms}  FILE    {label}"])
        node.setFont(0, self._mono_font)
        node.setForeground(0, QBrush(QColor(ACCENT_HI)))
        node.setData(0, _ROLE_KIND, "attachment")
        node.setData(0, _ROLE_RAW, label)
        node.setData(0, _ROLE_PATH, str(att.attachment) if att.attachment else "")
        node.setData(0, _ROLE_ATT_GAME, att.source.startswith("game:"))
        node.setData(0, _ROLE_LOADED, False)
        # Placeholder enables the expand arrow; replaced lazily on expand.
        placeholder = QTreeWidgetItem([i18n.tr("Loading…")])
        placeholder.setForeground(0, QBrush(QColor(DIM)))
        node.addChild(placeholder)
        parent.addChild(node)
        return node

    # ---- tree state & interactions -------------------------------------------
    def _capture_expanded_state(self) -> None:
        if not self._initialized_expansion:
            return
        for idx in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(idx)
            if top is None:
                continue
            key = top.data(0, _ROLE_KEY)
            if key:
                if top.isExpanded():
                    self._expanded_runs.add(str(key))
                else:
                    self._expanded_runs.discard(str(key))
            for j in range(top.childCount()):
                ch = top.child(j)
                if ch is not None and ch.data(0, _ROLE_KIND) == "group":
                    gkey = str(ch.data(0, _ROLE_KEY) or "")
                    if ch.isExpanded():
                        self._expanded_groups.add(gkey)
                    else:
                        self._expanded_groups.discard(gkey)

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        kind = item.data(0, _ROLE_KIND)
        if kind in {"run", "orphans"}:
            key = item.data(0, _ROLE_KEY)
            if key:
                self._expanded_runs.add(str(key))
            self._ensure_run_built(item)
        elif kind == "group":
            key = item.data(0, _ROLE_KEY)
            if key:
                self._expanded_groups.add(str(key))
        elif kind == "attachment" and not item.data(0, _ROLE_LOADED):
            self._load_attachment_body(item)

    def _on_item_collapsed(self, item: QTreeWidgetItem) -> None:
        kind = item.data(0, _ROLE_KIND)
        if kind in {"run", "orphans"}:
            key = item.data(0, _ROLE_KEY)
            if key:
                self._expanded_runs.discard(str(key))
        elif kind == "group":
            key = item.data(0, _ROLE_KEY)
            if key:
                self._expanded_groups.discard(str(key))

    def _load_attachment_body(self, item: QTreeWidgetItem) -> None:
        raw_path = item.data(0, _ROLE_PATH)
        is_game = bool(item.data(0, _ROLE_ATT_GAME))
        item.setData(0, _ROLE_LOADED, True)
        item.takeChildren()
        if not raw_path:
            return
        body = logview.read_head_and_tail(Path(raw_path), head_bytes=8192, tail_bytes=32768)
        if self.redact_box.isChecked():
            body = report.redact_for_share(body, game_log=is_game)
        if not body.strip():
            body = "(empty file)"
        leaf = QTreeWidgetItem([body.rstrip("\n")])
        leaf.setFont(0, self._mono_font)
        leaf.setForeground(0, QBrush(QColor(TEXT_SOFT)))
        leaf.setData(0, _ROLE_KIND, "attachment_body")
        leaf.setData(0, _ROLE_RAW, body)
        item.addChild(leaf)

    def _on_current_item_changed(
        self, current: QTreeWidgetItem | None, _prev: QTreeWidgetItem | None
    ) -> None:
        self._update_folder_hint()
        if current is None:
            return
        top = current
        while top.parent() is not None:
            top = top.parent()
        key = top.data(0, _ROLE_KEY)
        for run in self._timeline.runs:
            if _run_key(run) == key:
                self.status_strip.setText(_status_strip_html(run))
                break

    def _jump_to_error(self) -> None:
        if not self._error_items:
            return
        target = self._error_items[self._error_cursor % len(self._error_items)]
        while target.data(0, _ROLE_KIND) == "run":
            # A run not built yet: build it, its error leaves take its place in the list.
            self._error_cursor %= len(self._error_items)
            self._ensure_run_built(target)
            if not self._error_items:
                return
            target = self._error_items[self._error_cursor % len(self._error_items)]
        self._error_cursor = (self._error_cursor + 1) % len(self._error_items)
        ancestor = target.parent()
        while ancestor is not None:
            ancestor.setExpanded(True)
            ancestor = ancestor.parent()
        self.tree.setCurrentItem(target)
        self.tree.scrollToItem(target)

    # ---- text extraction, copy, save, folder ---------------------------------
    def _select_path(self, path: Path) -> None:
        target = str(path)
        for idx in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(idx)
            if top is not None and top.data(0, _ROLE_PATH) == target:
                self.tree.setCurrentItem(top)
                return

    def _selected_path(self) -> Path | None:
        cur = self.tree.currentItem()
        while cur is not None:
            val = cur.data(0, _ROLE_PATH)
            if val:
                return Path(str(val))
            cur = cur.parent()
        if self._timeline.runs and self._timeline.runs[0].path is not None:
            return self._timeline.runs[0].path
        if self._scope == _SCOPE_APP:
            p = self._directory / "nadare.log"
            return p if p.exists() else None
        return None

    def _collect_item_lines(self, item: QTreeWidgetItem, out: list[str]) -> None:
        self._ensure_run_built(item)
        raw = item.data(0, _ROLE_RAW)
        if raw:
            out.append(str(raw))
        for idx in range(item.childCount()):
            ch = item.child(idx)
            if ch is not None and ch.data(0, _ROLE_KIND) != "attachment_body":
                self._collect_item_lines(ch, out)

    def current_text(self) -> str:
        """Plain text of the visible timeline (redacted when the box is checked)."""
        lines: list[str] = []
        for idx in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(idx)
            if top is not None:
                self._collect_item_lines(top, lines)
        text = "\n".join(lines) + ("\n" if lines else "")
        return report.redact_for_share(text) if self.redact_box.isChecked() else text

    def selected_text(self) -> str:
        """Copy text of the current selection, or the full visible timeline if none selected."""
        if not self.tree.selectedItems():
            return self.current_text()
        lines: list[str] = []

        def walk(parent: QTreeWidgetItem) -> None:
            # In the order shown, not the order clicked, and a marked run's lines only once.
            for idx in range(parent.childCount()):
                item = parent.child(idx)
                if item is None:
                    continue
                if not item.isSelected():
                    walk(item)
                elif item.data(0, _ROLE_KIND) in {"run", "group", "orphans"}:
                    self._collect_item_lines(item, lines)
                else:
                    lines.append(str(item.data(0, _ROLE_RAW) or item.text(0)))
                    walk(item)

        walk(self.tree.invisibleRootItem())
        text = "\n".join(lines) + ("\n" if lines else "")
        return report.redact_for_share(text) if self.redact_box.isChecked() else text

    def refresh(self) -> None:
        """Re-read logs from disk while keeping expanded states."""
        self._load_selected()
        self._update_folder_hint()

    def _request_report(self) -> None:
        name = self._profile or (self._profiles[0] if self._profiles else "")
        self.report_requested.emit(name)

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.selected_text())
        flash_copied(self.copy)

    def _save_as(self) -> None:
        path = self._selected_path()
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
            QMessageBox.warning(self, "Save log", f"Could not save the log: {exc}")

    def _save_zip(self) -> None:
        suggested = str(Path.home() / f"nadare-logs-{datetime.now():%Y%m%d-%H%M}.zip")
        name, _filter = QFileDialog.getSaveFileName(
            self, "Save logs as zip", suggested, "Zip files (*.zip);;All files (*)"
        )
        if not name:
            return
        write = partial(
            logview.diagnostic_bundle,
            self._profiles,
            self._directory,
            name,
            profile=self._profile,
            redact=self.redact_box.isChecked(),
            game_folders=self._game_folders,
            app_only=self._scope == _SCOPE_APP,
        )
        try:
            waiting.run(self, i18n.tr("Saving the logs…"), write)
        except OSError as exc:
            QMessageBox.warning(self, "Save logs as zip", f"Could not save the zip: {exc}")

    def folder_to_open(self) -> Path:
        """The game's own log folder, else the selected log's folder, else the logs folder."""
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

    # ---- live follow mode ----------------------------------------------------
    def _tick(self) -> None:
        """Poll log files; refresh while keeping expanded run/group states intact (#2508)."""
        try:
            new_sigs = self._scan_signatures()
            if new_sigs == self._file_sigs:
                return
            scrollbar = self.tree.verticalScrollBar()
            was_at_bottom = scrollbar.value() >= scrollbar.maximum() - 4
            self._load_selected()
            if was_at_bottom:
                scrollbar.setValue(scrollbar.maximum())
        finally:
            if self._follow:
                self._timer.start()


__all__ = ["LogsDialog"]


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` readable by the user only: even redacted, a log says what they ran."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)
