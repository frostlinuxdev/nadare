# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The sidebar's games, as icons with or without their names.

Every profile in the library gets a tile: running games first, then installed
(or updatable) ones, then the rest (not installed yet, or no status yet), each
group alphabetical. The widget is presentation only — it renders the ``Status`` objects the main
window forwards and emits :attr:`SidebarGames.open_game` when a row is clicked.
"""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core import gamefacts
from ..core.backends import Status
from ..core.gamefacts import display_state, update_available
from .controls import ScrollHandle
from .game_order import game_sort_key, is_installed
from .i18n import tr
from .icon_tiles import fit_wide, icon_candidates, letter_tile
from .images import ImageLoader, _mtime_ns
from .library import display_title, game_menu
from .library_cards import ready_to_play
from .rail import OPEN_FILL, OPEN_LINE, show_name
from .theme import (
    ACCENT,
    ACCENT_HI,
    LIVE,
    WARN,
    cover_pixmap,
    load_card_pixmap,
    repolish,
    scaled,
)

ICON_SIZE = 48
ICON_RADIUS = 12
ROW_HEIGHT = 62  # the icon, the ring around the open game, and air
#: With names: the icon, the row, and where the icon and the name start and the name ends.
WIDE_ICON, WIDE_ROW, _WIDE_LEFT, _NAME_LEFT, _NAME_RIGHT = 32, 40, 18, 60, 18
#: How strongly a tile shows: the open or hovered game, the others, one that is not installed.
_LIT, _IDLE, _DIM = 1.0, 0.78, 0.38


def _running(status: Status | None) -> bool:
    if status is None:
        return False
    return gamefacts.is_running(status)


def _updatable(status: Status | None) -> bool:
    """An update is available, or a paused or interrupted update waits to finish (#2140)."""
    if status is not None and (status.data or {}).get("update_interrupted") is True:
        return True
    return update_available(status)


def icon_pixmap(profile: dict[str, Any], title: str):
    """A small square icon, or a placeholder without one."""
    art = fit_wide(load_card_pixmap(icon_candidates(profile)), ICON_SIZE)
    return cover_pixmap(art, ICON_SIZE, ICON_SIZE, title, radius=ICON_RADIUS)


class _TileIcon(QLabel):
    """The game's icon; ``opacity`` says how much it stands back."""

    opacity = _IDLE

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setOpacity(self.opacity)
        painter.drawPixmap(self.rect(), self.pixmap())
        painter.end()


class _StateBadge(QLabel):
    """Running or update: a sign with its own shape, so colour is never the only hint (#1136)."""

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        running = self.property("kind") == "running"
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor("#0a0e15"), 2))
        painter.setBrush(QColor(LIVE if running else WARN))
        painter.drawEllipse(QRectF(self.rect()).adjusted(1, 1, -1, -1))
        middle = QPointF(self.width() / 2, self.height() / 2)
        ink = QColor("#08131f")
        path = QPainterPath()
        if running:
            path.moveTo(middle + QPointF(-2.4, -3.8))
            path.lineTo(middle + QPointF(4.0, 0))
            path.lineTo(middle + QPointF(-2.4, 3.8))
            path.closeSubpath()
            painter.fillPath(path, ink)
        else:
            path.moveTo(middle + QPointF(0, 4))
            path.lineTo(middle + QPointF(0, -3.6))
            path.moveTo(middle + QPointF(-3.2, -0.6))
            path.lineTo(middle + QPointF(0, -3.8))
            path.lineTo(middle + QPointF(3.2, -0.6))
            painter.setPen(QPen(ink, 1.8))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.end()


class GameRow(QFrame):
    """One game: an icon, with its name when ``wide``. The open one is marked, and a badge says
    that it runs or has an update."""

    clicked = pyqtSignal(str)
    play_clicked = pyqtSignal(str)
    BADGE = 20
    wide = False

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
        self._dim = False
        self._ready = False
        self._second_click = False
        self.setObjectName("GameRow")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(ROW_HEIGHT)
        self.icon = _TileIcon(self)
        self.icon.setObjectName("GameRowIcon")
        self.icon.setFixedSize(ICON_SIZE, ICON_SIZE)
        self.icon.setPixmap(
            art if art is not None else letter_tile(title, ICON_SIZE, ICON_RADIUS)
        )
        self.dot = _StateBadge(self)
        self.dot.setObjectName("GameRowDot")
        self.dot.setFixedSize(self.BADGE, self.BADGE)
        self.dot.hide()
        self._set_title(title)
        self.set_active(active)
        self.set_state(None)

    def set_wide(self, wide: bool) -> None:
        if wide == self.wide:
            return
        self.wide = wide
        self.setFixedHeight(WIDE_ROW if wide else ROW_HEIGHT)
        side = WIDE_ICON if wide else ICON_SIZE
        self.icon.setFixedSize(side, side)
        self._place_icon()
        self.update()

    def _name_font(self) -> QFont:
        font = QFont(self.font())
        active = self.property("active") == "true"
        font.setWeight(QFont.Weight.DemiBold if active else QFont.Weight.Medium)
        return font

    def _shown_name(self) -> str:
        room = self.width() - _NAME_LEFT - _NAME_RIGHT
        metrics = QFontMetrics(self._name_font())
        return metrics.elidedText(self.accessibleName(), Qt.TextElideMode.ElideRight, room)

    def name_is_cut(self) -> bool:
        return self._shown_name() != self.accessibleName()

    def _set_title(self, title: str) -> None:
        self.setAccessibleName(str(title))
        self._say_state()

    def _say_state(self) -> None:
        """The name, and the state in words, at the pointer and to a screen reader."""
        lines = [self.accessibleName(), self.accessibleDescription()]
        if self._ready:
            lines.append(tr("Double-click to play"))
        # Titles are user-controlled: a tooltip must never render one as markup (#1207 b234).
        self.setToolTip(Qt.convertFromPlainText("\n".join(line for line in lines if line)))

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._place_icon()

    def _place_icon(self) -> None:
        side = self.icon.width()
        left = _WIDE_LEFT if self.wide else (self.width() - side) // 2
        top = (self.height() - side) // 2
        self.icon.move(left, top)
        over = side - self.BADGE + 5
        self.dot.move(left + over, top + over)

    def _sync_look(self) -> None:
        lit = self.property("active") == "true" or self.underMouse()
        opacity = _LIT if lit else _DIM if self._dim else _IDLE
        if self.icon.opacity != opacity:
            self.icon.opacity = opacity
            self.icon.update()
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().enterEvent(event)
        self._sync_look()
        if not self.wide or self.name_is_cut():
            show_name(self, self.toolTip())

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().leaveEvent(event)
        self._sync_look()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        active = self.property("active") == "true"
        if self.wide:
            self._paint_name(active)
            return
        if not active and not self.hasFocus():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(ACCENT if active and not self.hasFocus() else ACCENT_HI), 2))
        ring = QRectF(self.icon.geometry()).adjusted(-4, -4, 4, 4)
        painter.drawRoundedRect(ring, ICON_RADIUS + 4, ICON_RADIUS + 4)
        painter.end()

    def _paint_name(self, active: bool) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if active or self.underMouse() or self.hasFocus():
            painter.setPen(OPEN_LINE if active else Qt.PenStyle.NoPen)
            if self.hasFocus():
                painter.setPen(QPen(QColor(ACCENT_HI), 2))
            painter.setBrush(OPEN_FILL if active else QColor(110, 168, 255, 26))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(10, 1, -10, -1), 9, 9)
        painter.setFont(self._name_font())
        painter.setPen(QColor("#ffffff" if active else "#8595b3" if self._dim else "#cfdaf0"))
        place = self.rect().adjusted(_NAME_LEFT, 0, -_NAME_RIGHT, 0)
        where = int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        painter.drawText(place, where, self._shown_name())
        painter.end()

    def update_content(self, profile: dict[str, Any], title: str) -> None:
        """Refresh title/icon in place when the profile changed; cheap otherwise."""
        key = (
            title,
            profile.get("backend"),
            tuple((path, _mtime_ns(path)) for path in icon_candidates(profile)),
        )
        if key == self._content_key:
            return
        self._content_key = key
        self._set_title(title)
        self.set_icon_art(None, title)

    def set_icon_art(self, art: Any, title: str) -> None:
        """Apply a decoded icon, or restore the lightweight placeholder."""
        self.icon.setPixmap(
            cover_pixmap(art, ICON_SIZE, ICON_SIZE, title, radius=ICON_RADIUS)
            if art is not None and not art.isNull()
            else letter_tile(title, ICON_SIZE, ICON_RADIUS)
        )

    def set_state(self, status: Status | None) -> None:
        """Show the badge of a running game or of one with an update."""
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
        self.setAccessibleDescription(label)
        self._ready = kind != "running" and status is not None and ready_to_play(status)
        self._say_state()
        # Steam dims what is in the library but not on disk. Only a reported "not installed"
        # dims: no status yet (the first probe is running) or an error keeps the normal look.
        state = (status.state or "").strip().lower() if status is not None else ""
        self._dim = state == "not_installed" and not _updatable(status)
        self._sync_look()

    def set_active(self, active: bool) -> None:
        self.setProperty("active", "true" if active else "false")
        self._sync_look()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            # Playing waits for the release: it may ask a question first, in a window of its own.
            (self.play_clicked if self._second_click else self.clicked).emit(self.profile)
        self._second_click = False
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """The first click opened the game's page; the second one plays."""
        self._second_click = event.button() == Qt.MouseButton.LeftButton
        event.accept()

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
    """Scrollable list of the games: running, installed, a line, then the rest."""

    open_game = pyqtSignal(str)
    play_game = pyqtSignal(str)
    remove_game = pyqtSignal(str)
    favourite_toggled = pyqtSignal(str, bool)
    wide = False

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

        self.heading = QLabel(tr("GAMES"))
        self.heading.setObjectName("SidebarHeading")
        self.heading.setContentsMargins(scaled(20), 0, 0, scaled(2))
        self.heading.hide()
        root.addWidget(self.heading)

        self._container = QWidget()
        self._container.setObjectName("SidebarGamesContainer")
        self._rows_layout = QVBoxLayout(self._container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(4)
        self.divider = QFrame()
        self.divider.setObjectName("SidebarDivider")
        self.divider.setFixedSize(ICON_SIZE // 2, 1)
        self.divider.hide()
        self._rows_layout.addWidget(self.divider, 0, Qt.AlignmentFlag.AlignHCenter)
        self._rows_layout.addStretch(1)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("SidebarScroll")
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # Tab goes to the items, not the frame
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self._container)
        self.scroll_handle = ScrollHandle(self.scroll)
        root.addWidget(self.scroll, 1)
        # After the rows have their places: the open game must not stay outside the list.
        self._reveal = QTimer(self)
        self._reveal.setSingleShot(True)
        self._reveal.setInterval(0)
        self._reveal.timeout.connect(self._show_open_game)

        self._rebuild()

    def set_wide(self, wide: bool) -> None:
        """Show the names beside the icons, or the icons alone."""
        self.wide = wide
        self.heading.setVisible(wide)
        self._rows_layout.setSpacing(1 if wide else 4)
        self.divider.setFixedSize(scaled(172) if wide else ICON_SIZE // 2, 1)
        for row in self._rows.values():
            row.set_wide(wide)
        self._reveal.start()

    def _show_open_game(self) -> None:
        row = self._rows.get(self._active)
        if row is not None:
            self._rows_layout.activate()
            self.scroll.ensureWidgetVisible(row, 0, 4)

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
            self._rebuild(only=profile)
            return
        row = self._rows.get(profile)
        if row is not None:
            row.set_state(status)
        self._place_divider()

    def set_hide_uninstalled(self, hide: bool) -> None:
        """Hide games that are known not to be installed (the open game always stays)."""
        if bool(hide) != self._hide_uninstalled:
            self._hide_uninstalled = bool(hide)
            self._rebuild()

    def set_active(self, profile: str) -> None:
        self._active = profile or ""
        self._reveal.start()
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
        entries: list[tuple[int, bool, str, str]] = []
        for name in self._profiles:
            status = self._statuses.get(name)
            if self._hidden(name, status):
                continue
            title = display_title(name, self._profiles)
            favourite = bool(self._profiles[name].get("favourite"))
            entries.append(game_sort_key(name, title, status, favourite=favourite))
        entries.sort()
        return [entry[-1] for entry in entries]

    def _place_divider(self) -> None:
        """A line above the games that are not installed.

        None without games on both sides, and none while one of the lower games has not
        reported: it may be installed.
        """
        names = list(self._rows)
        above = 0
        while above < len(names):
            status = self._statuses.get(names[above])
            if not (_running(status) or is_installed(status)):
                break
            above += 1
        below = names[above:]
        shown = bool(above and below) and all(name in self._statuses for name in below)
        if shown:
            self._rows_layout.removeWidget(self.divider)
            self._rows_layout.insertWidget(
                above, self.divider, 0, Qt.AlignmentFlag.AlignHCenter
            )
        self.divider.setVisible(shown)

    def _show_menu(self, row: GameRow, pos) -> None:
        status = self._statuses.get(row.profile)
        menu = game_menu(self, row.profile, status is not None and ready_to_play(status))
        menu.popup(row.mapToGlobal(pos))

    def _rebuild(self, only: str | None = None) -> None:
        """Bring the rows up to date and in order. With ``only``, just that game's status
        changed: the other rows are moved, not refreshed (that looks at every cover file)."""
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

        placed = set(self._rows)
        self._rows_layout.removeWidget(self.divider)  # or every row below it is moved again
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
                row.play_clicked.connect(self.play_game.emit)
                self._rows[name] = row
                row.set_wide(self.wide)
                row.update_content(profile, title)
                self._request_icon(name, row, profile, title)
            elif only is None:
                previous_key = row._content_key
                row.update_content(profile, title)
                if row._content_key != previous_key:
                    self._request_icon(name, row, profile, title)
                row.set_active(name == self._active)
            if only is None or name == only or name not in placed:
                row.set_state(self._statuses.get(name))
            item = self._rows_layout.itemAt(index)
            if item is None or item.widget() is not row:
                self._rows_layout.insertWidget(index, row)

        # Keep the mapping's order in sync with the visual order (profiles()).
        self._rows = {name: self._rows[name] for name in order}
        self._place_divider()
        self._container.adjustSize()
        rows = list(self._rows.values())
        for before, after in zip(rows, rows[1:], strict=False):
            if before.nextInFocusChain() is not after:
                QWidget.setTabOrder(before, after)  # Tab follows the rows after a move

    def _request_icon(
        self, name: str, row: GameRow, profile: dict[str, Any], title: str
    ) -> None:
        """Decode large cover files off the GUI thread and ignore stale results."""
        candidates = icon_candidates(profile)
        token = (row._content_key, tuple(candidates))
        self._icon_tokens[name] = token

        def apply(pixmap) -> None:
            if self._rows.get(name) is not row or self._icon_tokens.get(name) != token:
                return
            row.set_icon_art(fit_wide(pixmap, ICON_SIZE), title)

        self._images.request(candidates, ICON_SIZE, ICON_SIZE, apply, crop=False)

    def reload_icons(self) -> None:
        """Show icons that were fetched or replaced since the rows were made."""
        for name, row in self._rows.items():
            profile, title = self._profiles[name], display_title(name, self._profiles)
            row.update_content(profile, title)
            self._request_icon(name, row, profile, title)


__all__ = ["GameRow", "SidebarGames", "icon_pixmap", "is_installed"]
