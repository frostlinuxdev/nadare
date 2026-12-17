# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The sidebar's game list.

Every profile in the library gets a row: running games first, then installed
(or updatable) ones, then the rest (not installed yet, or no status yet), each
group alphabetical. The widget is presentation only — it renders the ``Status`` objects the main
window forwards and emits :attr:`SidebarGames.open_game` when a row is clicked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFontMetrics, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core import gamefacts
from ..core.backends import Status
from ..core.gamefacts import display_state, update_available
from .game_order import game_sort_key, is_installed
from .images import ImageLoader
from .library import display_title, game_menu, profile_art_candidates
from .library_cards import ready_to_play
from .theme import cover_pixmap, load_card_pixmap, repolish

ICON_SIZE = 28
ROW_HEIGHT = 38


def _running(status: Status | None) -> bool:
    if status is None:
        return False
    return gamefacts.is_running(status)


def _updatable(status: Status | None) -> bool:
    """An update is available, or a paused or interrupted update waits to finish (#2140)."""
    if status is not None and (status.data or {}).get("update_interrupted") is True:
        return True
    return update_available(status)


def _icon_candidates(profile: dict[str, Any]) -> list[str]:
    """Return the logo then cover/hero candidates for one sidebar row."""
    candidates: list[str] = []
    logo = profile.get("logo")
    if logo:
        # ``logo`` is not is_file()-checked like profile_art_candidates: a FIFO
        # or other non-regular file would make QPixmap block while it reads.
        try:
            path = Path(str(logo)).expanduser()
            if path.is_file():
                candidates.append(str(path))
        except (TypeError, ValueError, RuntimeError, OSError):
            pass  # includes RuntimeError from an unresolvable ``~user``
    candidates.extend(profile_art_candidates(profile))
    return candidates


def _fit_wide(art: QPixmap | None) -> QPixmap | None:
    """Keep both ends of a wide NIKKE logo through the square cover crop (#2470)."""
    if art is None or art.width() <= art.height():
        return art
    scaled = art.scaledToWidth(ICON_SIZE, Qt.TransformationMode.SmoothTransformation)
    square = QPixmap(ICON_SIZE, ICON_SIZE)
    square.fill(Qt.GlobalColor.transparent)
    painter = QPainter(square)
    painter.drawPixmap(0, (ICON_SIZE - scaled.height()) // 2, scaled)
    painter.end()
    return square


def icon_pixmap(profile: dict[str, Any], title: str):
    """A small square icon: the logo, then cover/hero, then a placeholder."""
    candidates = _icon_candidates(profile)
    art = load_card_pixmap(candidates)
    if profile.get("backend") == "launcher-nikke":
        art = _fit_wide(art)
    return cover_pixmap(art, ICON_SIZE, ICON_SIZE, title, radius=8)


class GameRow(QFrame):
    """One installed game: icon, elided title and a running/update dot."""

    clicked = pyqtSignal(str)

    def __init__(
        self,
        profile: str,
        title: str,
        art: Any = None,
        *,
        active: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.profile = profile
        self._content_key: tuple[Any, ...] | None = None
        self.setObjectName("GameRow")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(str(title))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(ROW_HEIGHT)
        self.setToolTip(Qt.convertFromPlainText(str(title)))

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 8, 4)
        layout.setSpacing(9)

        self.icon = QLabel()
        self.icon.setObjectName("GameRowIcon")
        self.icon.setFixedSize(ICON_SIZE, ICON_SIZE)
        self.icon.setPixmap(
            art if art is not None else cover_pixmap(None, ICON_SIZE, ICON_SIZE, title, 8)
        )
        layout.addWidget(self.icon)

        metrics = QFontMetrics(self.font())
        self.title_label = QLabel(
            metrics.elidedText(str(title), Qt.TextElideMode.ElideRight, 150)
        )
        self.title_label.setObjectName("GameRowTitle")
        # Profile titles are user-controlled: never render them as rich text.
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setToolTip(Qt.convertFromPlainText(title))
        # A second, small line says "Playing" while the game runs (#1136): words as well as
        # the green dot, so the state never rests on colour alone. No animation.
        self.playing_label = QLabel("Playing")
        self.playing_label.setObjectName("GameRowPlaying")
        self.playing_label.hide()
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(0)
        text.addStretch(1)
        text.addWidget(self.title_label)
        text.addWidget(self.playing_label)
        text.addStretch(1)
        layout.addLayout(text, 1)

        self.dot = QLabel("")
        self.dot.setObjectName("GameRowDot")
        self.dot.setFixedSize(8, 8)
        self.dot.hide()
        layout.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.set_active(active)
        self.set_state(None)

    def update_content(self, profile: dict[str, Any], title: str) -> None:
        """Refresh title/icon in place when the profile changed; cheap otherwise."""
        key = (
            title,
            profile.get("backend"),
            profile.get("logo"),
            tuple(profile_art_candidates(profile)),
        )
        if key == self._content_key:
            return
        self._content_key = key
        metrics = QFontMetrics(self.font())
        self.title_label.setText(
            metrics.elidedText(str(title), Qt.TextElideMode.ElideRight, 150)
        )
        # Plain text, like the constructor: a title must never render as rich text (#1207 b234).
        tip = Qt.convertFromPlainText(str(title))
        self.title_label.setToolTip(tip)
        self.setToolTip(tip)
        self.setAccessibleName(str(title))
        self.set_icon_art(None, title)

    def set_icon_art(self, art: Any, title: str) -> None:
        """Apply a decoded icon, or restore the lightweight placeholder."""
        self.icon.setPixmap(cover_pixmap(art, ICON_SIZE, ICON_SIZE, title, radius=8))

    def set_state(self, status: Status | None) -> None:
        """Show the running dot (green) with "Playing", or the update dot (amber)."""
        if _running(status):
            kind = "running"
        elif _updatable(status):
            kind = "update"
        else:
            kind = ""
        self.dot.setProperty("kind", kind)
        repolish(self.dot)
        self.dot.setVisible(bool(kind))
        label = {"running": "Playing", "update": "Update available"}.get(kind, "")
        self.dot.setAccessibleName(label)
        self.dot.setToolTip(label)
        self.playing_label.setVisible(kind == "running")
        self.setAccessibleDescription(label)
        # Steam dims what is in the library but not on disk. Only a reported "not installed"
        # dims: no status yet (the first probe is running) or an error keeps the normal look.
        state = (status.state or "").strip().lower() if status is not None else ""
        dim = state == "not_installed" and not _updatable(status)
        self.title_label.setProperty("dim", "true" if dim else "false")
        repolish(self.title_label)
        if dim and self.icon.graphicsEffect() is None:
            effect = QGraphicsOpacityEffect(self.icon)
            effect.setOpacity(0.45)
            self.icon.setGraphicsEffect(effect)
        elif not dim and self.icon.graphicsEffect() is not None:
            self.icon.setGraphicsEffect(None)

    def set_active(self, active: bool) -> None:
        value = "true" if active else "false"
        self.setProperty("active", value)
        self.title_label.setProperty("active", value)
        repolish(self)
        repolish(self.title_label)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit(self.profile)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Enter/Space open the game, like a library card."""
        if event.key() == Qt.Key.Key_Menu or (
            event.key() == Qt.Key.Key_F10 and event.modifiers() == Qt.KeyboardModifier.ShiftModifier
        ):
            self.customContextMenuRequested.emit(self.rect().center())
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit(self.profile)
            event.accept()
            return
        super().keyPressEvent(event)


class SidebarGames(QWidget):
    """Scrollable list of installed games, ordered running-first then A-Z."""

    open_game = pyqtSignal(str)
    play_game = pyqtSignal(str)
    remove_game = pyqtSignal(str)
    favourite_toggled = pyqtSignal(str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SidebarGames")
        self._profiles: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, Status] = {}
        self._active = ""
        self._hide_uninstalled = False
        self._rows: dict[str, GameRow] = {}
        self._images = ImageLoader(capacity=128, parent=self)
        self._icon_tokens: dict[str, tuple] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        self.header = QLabel("GAMES")
        self.header.setObjectName("Section")
        root.addWidget(self.header)

        self._container = QWidget()
        self._container.setObjectName("SidebarGamesContainer")
        self._rows_layout = QVBoxLayout(self._container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(2)
        self._rows_layout.addStretch(1)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("SidebarScroll")
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # Tab goes to the items, not the frame
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self._container)
        root.addWidget(self.scroll, 1)

        self._rebuild()

    # ---- data --------------------------------------------------------------
    def set_profiles(
        self, profiles: dict[str, dict[str, Any]], statuses: dict[str, Status] | None = None
    ) -> None:
        """Replace the profile set, keeping (or replacing) the known statuses."""
        self._profiles = profiles
        if statuses is not None:
            self._statuses = dict(statuses)
        # A removed profile's status must not survive into a later profile that
        # happens to reuse the same name.
        known = set(profiles)
        self._statuses = {
            name: status for name, status in self._statuses.items() if name in known
        }
        self._rebuild()

    def set_status(self, profile: str, status: Status) -> None:
        """Record one backend status result and refresh the list live."""
        if profile not in self._profiles:
            return  # a late result for a removed game must not outlive it (#1207 b233)
        previous_order = list(self._rows)
        self._statuses[profile] = status
        if self._ordered() != previous_order:
            self._rebuild()
            return
        row = self._rows.get(profile)
        if row is not None:
            row.set_state(status)

    def set_hide_uninstalled(self, hide: bool) -> None:
        """Hide games that are known not to be installed (the open game always stays)."""
        if bool(hide) != self._hide_uninstalled:
            self._hide_uninstalled = bool(hide)
            self._rebuild()

    def set_active(self, profile: str) -> None:
        self._active = profile or ""
        # The open game is never hidden: leaving it may hide it again.
        if self._ordered() != list(self._rows):
            self._rebuild()
            return
        for name, row in self._rows.items():
            row.set_active(name == self._active)

    # ---- inspection --------------------------------------------------------
    def row(self, profile: str) -> GameRow | None:
        return self._rows.get(profile)

    def profiles(self) -> list[str]:
        """The profiles currently shown, in display order."""
        return list(self._rows)

    # ---- rendering ---------------------------------------------------------
    def _hidden(self, name: str, status: Status | None) -> bool:
        # Only a reported "not installed" hides a row: a game with no status yet (the first
        # probe is still running) or an error state stays visible.
        return (
            self._hide_uninstalled
            and name != self._active
            and status is not None
            and display_state(status).strip().lower() == "not_installed"
            and not _updatable(status)
            # Keep running games visible even with a stale install state.
            and not _running(status)
        )

    def _ordered(self) -> list[str]:
        entries: list[tuple[int, str, str]] = []
        for name in self._profiles:
            status = self._statuses.get(name)
            if self._hidden(name, status):
                continue
            title = display_title(name, self._profiles)
            entries.append(game_sort_key(name, title, status))
        entries.sort()
        return [name for _rank, _title, name in entries]

    def _show_menu(self, row: GameRow, pos) -> None:
        status = self._statuses.get(row.profile)
        menu = game_menu(self, row.profile, status is not None and ready_to_play(status))
        menu.popup(row.mapToGlobal(pos))

    def _rebuild(self) -> None:
        # Reuse rows keyed by profile: a status race must never delete the row
        # whose mouse handler is still on the stack (that raised RuntimeError).
        order = self._ordered()
        wanted = set(order)
        for name in list(self._rows):
            if name not in wanted:
                row = self._rows.pop(name)
                self._icon_tokens.pop(name, None)
                row.setParent(None)
                row.deleteLater()

        for index, name in enumerate(order):
            profile = self._profiles[name]
            title = display_title(name, self._profiles)
            row = self._rows.get(name)
            if row is None:
                row = GameRow(
                    name,
                    title,
                    active=(name == self._active),
                    parent=self._container,
                )
                row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                row.customContextMenuRequested.connect(lambda pos, r=row: self._show_menu(r, pos))
                row.clicked.connect(self.open_game.emit)
                self._rows[name] = row
                row.update_content(profile, title)
                self._request_icon(name, row, profile, title)
            else:
                previous_key = row._content_key
                row.update_content(profile, title)
                if row._content_key != previous_key:
                    self._request_icon(name, row, profile, title)
                row.set_active(name == self._active)
            row.set_state(self._statuses.get(name))
            self._rows_layout.insertWidget(index, row)

        self.header.setVisible(bool(self._rows))
        self._container.adjustSize()
        # Keep the mapping's order in sync with the visual order (profiles()).
        self._rows = {name: self._rows[name] for name in order}

    def _request_icon(
        self, name: str, row: GameRow, profile: dict[str, Any], title: str
    ) -> None:
        """Decode large cover files off the GUI thread and ignore stale results."""
        candidates = _icon_candidates(profile)
        fit = profile.get("backend") == "launcher-nikke"
        token = (row._content_key, tuple(candidates))
        self._icon_tokens[name] = token

        def apply(pixmap) -> None:
            if self._rows.get(name) is not row or self._icon_tokens.get(name) != token:
                return
            row.set_icon_art(_fit_wide(pixmap) if fit else pixmap, title)

        self._images.request(
            candidates, ICON_SIZE, ICON_SIZE, apply, crop=not fit, cover=True
        )


__all__ = ["GameRow", "SidebarGames", "icon_pixmap", "is_installed"]
