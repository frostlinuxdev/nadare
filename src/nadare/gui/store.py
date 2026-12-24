# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The built-in game store grid."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import replace
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core import artwork, upcoming
from ..core.diskspace import human_size
from ..core.storecatalog import StoreEntry, store_games, unavailable_games
from . import pooltasks
from .banner import InfoBanner
from .controls import ScrollHandle
from .images import ImageLoader
from .library_cards import CARD_WIDTH, TileLayout, _elide_name
from .links import open_external
from .logs_dialog import LogsDialog
from .posters import PosterArt, art_height_for, art_shape, caption_rects, poster_height_for
from .shadows import CastShadows
from .theme import scaled, svg_icon
from .workers import CallTask

#: How long a cover that failed to download waits before it is asked for again (#900).
COVER_RETRY_SECONDS = 60.0

log = logging.getLogger(__name__)


class _FetchSignals(QObject):
    finished = pyqtSignal(str, object)


class _FetchArt(QRunnable):
    """Fetch one cover away from the GUI thread.

    The signals object belongs to the page, not to the runnable: Qt deletes a finished
    runnable on a pool thread, and a QObject made on the GUI thread must not die there.
    """

    def __init__(
        self, kind: str, title: str, signals: _FetchSignals, *, wide_too: bool = False
    ) -> None:
        super().__init__()
        #: A game in the library also shows its wide art, at the top of that page.
        self.wide_too = wide_too
        self.kind = kind
        self.title = title
        self.signals = signals

    def run(self) -> None:
        if pooltasks.exiting():
            return
        with pooltasks.droppable():
            self._fetch()

    def _fetch(self) -> None:
        try:
            from ..core import steamstore

            # The catalog kind stays the backend, so the curated index still answers for it;
            # the Steam app id rides along so the Steam source finds this game's library art.
            profile = {"backend": self.kind}
            appid = steamstore.app_id_of(self.kind)
            if appid:
                profile["steam_app_id"] = appid
            path = artwork.fetch(profile, self.title, "cover")
            width, height = art_shape(str(path)) if path else (0, 0)
            upright = height > width > 0
            if self.wide_too or not upright:
                wide = artwork.fetch(profile, self.title, "cover", art="wide")
                # A wide cover that was picked by hand stays, as in the Library; the game's
                # background only stands in for one that was not.
                if not upright and not (path and artwork.is_first_index_cover(self.kind, path)):
                    path = wide or path
            if path is None:
                path = artwork.fetch(profile, self.title, "tile")
        except Exception:  # noqa: BLE001 - missing art degrades to the placeholder
            path = None
        try:
            self.signals.finished.emit(self.kind, path)
        except RuntimeError:  # the page was destroyed while the fetch ran
            pass


class _Poster(QFrame):
    """A poster with two lines of text under it, for a game that can be added or is coming."""

    resized = pyqtSignal()

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._title, self._meta = title, ""
        self._art_source: Any = None
        self.setObjectName("StoreCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.art = PosterArt(self)
        self.title_label = QLabel(self)
        self.title_label.setObjectName("PosterTitle")
        self.meta_label = QLabel(self)
        self.meta_label.setObjectName("PosterMeta")
        for label in (self.title_label, self.meta_label):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def activate(self) -> None:
        """What a click, Enter or Space does."""

    def resize_tile(self, width: int) -> None:
        tall = art_height_for(width)
        self.setFixedSize(width, poster_height_for(width))
        self.art.setGeometry(0, 0, width, tall)
        self.art.show_art(self._art_source, self._title)
        self._write()
        self.resized.emit()

    def _write(self) -> None:
        name, meta = caption_rects(self.width())
        _elide_name(self.title_label, self._title, name)
        _elide_name(self.meta_label, self._meta, meta)

    def set_art(self, pixmap: Any) -> None:
        self._art_source = pixmap
        self.art.show_art(pixmap, self._title)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self.art.set_hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self.art.set_hover(False)
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().focusInEvent(event)
        self.art.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().focusOutEvent(event)
        self.art.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.activate()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.activate()
        super().mouseReleaseEvent(event)


class StoreCard(_Poster):
    """Focusable, clickable poster for one built-in catalog entry."""

    activated = pyqtSignal(str)

    def __init__(
        self,
        entry: StoreEntry,
        parent: QWidget | None = None,
        *,
        art_title: str | None = None,
        art_kind: str | None = None,
        has_art: bool | None = None,
        kinds: tuple[str, ...] = (),
    ) -> None:
        super().__init__(entry.title, parent)
        self.entry = entry
        self.setEnabled(entry.available)
        #: The title the cover is looked up by (a game with several builds shows the game's name).
        self.art_title = art_title or entry.title
        #: Which build's cover this card shows (the game's lead build, whatever filter is on).
        self.art_kind = art_kind or entry.kind
        #: Whether that build has a cover to fetch (the lead build's, not a filtered one's).
        self.has_art = entry.has_art if has_art is None else has_art
        #: Every build this card stands for.
        self.kinds = kinds or (entry.kind,)
        size = f"~{human_size(entry.size_bytes)}" if entry.size_bytes else ""
        # How it is delivered matters once the game is picked; there the dialog says it.
        extra = size or (entry.delivery_label if entry.delivery_label.endswith("versions") else "")
        self._meta = " · ".join(part for part in (entry.tier, extra) if part)
        self.setToolTip("\n".join((entry.title, entry.delivery_label, entry.tier_help)))
        self.added_marker = QLabel("In library", self)
        self.added_marker.setObjectName("TileBadge")
        self.added_marker.setProperty("state", "good")
        self.added_marker.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.added_marker.setVisible(entry.installed)
        self.resize_tile(CARD_WIDTH)
        self._describe()

    def activate(self) -> None:
        self.activated.emit(self.entry.kind)

    def resize_tile(self, width: int) -> None:
        super().resize_tile(width)
        self.added_marker.ensurePolished()
        self.added_marker.setGeometry(
            scaled(10), scaled(10), self.added_marker.sizeHint().width(), scaled(22)
        )

    def _describe(self) -> None:
        """What a screen reader says after the title: tier, delivery, size, added."""
        parts = [self.entry.tier, self.entry.delivery_label]
        if self.entry.size_bytes:
            parts.append(f"about {human_size(self.entry.size_bytes)}")
        if not self.added_marker.isHidden():
            parts.append("already in your library")
        self.setAccessibleDescription(". ".join(parts))

    def set_added(self, added: bool) -> None:
        self.added_marker.setVisible(added)
        self._describe()


class UpcomingCard(_Poster):
    """A game that is not out yet; a click visits its official website."""

    def __init__(self, item: upcoming.Upcoming, parent: QWidget) -> None:
        super().__init__(item.title, parent)
        self.item = item
        self._meta = " · ".join(part for part in (item.when, item.publisher) if part)
        self.setAccessibleDescription(self._meta)
        if item.link:
            self.setToolTip(f"{item.title}\nOpen the official page")
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.resize_tile(CARD_WIDTH)

    def activate(self) -> None:
        if self.item.link:
            open_external(self.item.link)


class StorePage(QWidget):
    """Searchable and filterable grid of available built-in catalog games."""

    entry_activated = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        self._installed_kinds: frozenset[str] = frozenset()
        self._cards: dict[str, StoreCard] = {}
        #: Every build's kind -> the card of its game (a game with several builds has one card).
        self._card_for_kind: dict[str, StoreCard] = {}
        self._art_started = False
        self._built = False
        # Checked on first show: finding missing backends imports every backend, which is
        # not start-up work while the Library is the page on screen.
        self._unavailable_reported = False
        self._upcoming_items: list[upcoming.Upcoming] = []
        self._upcoming_cards: list[UpcomingCard] = []
        self._upcoming_loading = False
        self._upcoming_art_paths: dict[str, str] = {}
        self._upcoming_art_requested: set[str] = set()
        self._upcoming_art_failed: set[str] = set()
        self._art_requested: set[str] = set()
        #: When each cover that failed last failed, so it is retried later, not all session.
        self._art_failed_at: dict[str, float] = {}
        #: Fetched cover files by kind, so cards rebuilt by a search keep their art.
        self._art_paths: dict[str, str] = {}
        self._images = ImageLoader(parent=self)
        self._art_signals = _FetchSignals()
        self._art_signals.finished.connect(self._on_art_fetched)

        root = QVBoxLayout(self)
        # The list reaches both sides of the page and up to the search line, so that the
        # posters' shadows have room; its content keeps the distance instead.
        root.setContentsMargins(0, scaled(26), 0, 0)
        root.setSpacing(scaled(6))

        controls = QHBoxLayout()
        controls.setContentsMargins(scaled(32), 0, scaled(32), 0)
        controls.setSpacing(scaled(10))
        heading = QLabel("Store")
        heading.setObjectName("PageTitle")
        controls.addWidget(heading)
        controls.addStretch(1)
        self.search = QLineEdit()
        self.search.setObjectName("LibrarySearch")
        self.search.setPlaceholderText("Search games")
        self.search.setAccessibleName("Search games")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedHeight(scaled(40))
        self.search.setMinimumWidth(scaled(180))
        self.search.setMaximumWidth(scaled(300))
        self.search.addAction(
            svg_icon("search", scaled(17)), QLineEdit.ActionPosition.LeadingPosition
        )
        controls.addWidget(self.search, 3)

        self.tier_filter = QComboBox()
        self.tier_filter.setObjectName("PageFilter")
        self.tier_filter.setFixedHeight(scaled(40))
        self.tier_filter.setAccessibleName("Filter by support tier")
        self.tier_filter.addItems(("All tiers", "Verified", "Experimental"))
        controls.addWidget(self.tier_filter)
        root.addLayout(controls)

        self.unavailable_banner = InfoBanner()
        self.unavailable_banner.action_clicked.connect(self._open_logs)
        banner_row = QVBoxLayout()
        banner_row.setContentsMargins(scaled(32), scaled(12), scaled(32), 0)
        banner_row.addWidget(self.unavailable_banner)
        root.addLayout(banner_row)
        QWidget.setTabOrder(self.search, self.tier_filter)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("StoreScroll")
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Over the page: a bar beside it would shrink every poster once the list is long.
        self.scroll_handle = ScrollHandle(self.scroll)
        self._container = QWidget()
        self._container.setObjectName("StoreContainer")
        self._flow = TileLayout(self._container)
        self._container.setLayout(self._flow)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(scaled(32), scaled(12), scaled(32), scaled(40))
        CastShadows(content, lambda: content.findChildren(PosterArt))
        content_layout.setSpacing(scaled(34))
        content_layout.addWidget(self._container)
        self.upcoming_row = QWidget()
        row_layout = QVBoxLayout(self.upcoming_row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(scaled(14))
        coming_heading = QLabel("Coming soon")
        coming_heading.setObjectName("LibrarySection")
        row_layout.addWidget(coming_heading)
        self._upcoming_container = QWidget()
        self._upcoming_flow = TileLayout(self._upcoming_container)
        row_layout.addWidget(self._upcoming_container)
        content_layout.addWidget(self.upcoming_row)
        content_layout.addStretch(1)
        self.upcoming_row.hide()
        self.scroll.setWidget(content)
        #: Cards whose size changed: their art is decoded again once resizing stops.
        self._redecode = QTimer(self)
        self._redecode.setSingleShot(True)
        self._redecode.setInterval(150)
        self._redecode.timeout.connect(self._decode_all)

        self.empty_label = QLabel("No games match your search.")
        self.empty_label.setObjectName("Muted")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.results = QStackedWidget()
        self.results.addWidget(self.scroll)
        self.results.addWidget(self.empty_label)
        root.addWidget(self.results, 1)

        self.search.textChanged.connect(self.refresh)
        self.tier_filter.currentTextChanged.connect(self.refresh)

    def _open_logs(self) -> None:
        """Open the app log, where each unavailable backend was just named."""
        self._logs_dialog = LogsDialog([], parent=self)
        self._logs_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._logs_dialog.show()

    def _report_unavailable_games(self) -> None:
        """Name the games this build lost in the Store, and in the app log."""
        missing = unavailable_games()
        if not missing:
            self.unavailable_banner.hide_banner()
            return
        for kind, title in missing:
            log.warning(
                "backend %s (%s) is not available in this build; the Store cannot list it",
                kind,
                title,
            )
        count = len(missing)
        noun = "game" if count == 1 else "games"
        titles = ", ".join(title for _kind, title in missing)
        self.unavailable_banner.show_message(
            f"{count} {noun} are not available in this version of Nadare: {titles}.",
            "Open logs",
            dismissible=False,
        )

    def _decode_all(self) -> None:
        for card in tuple(self._cards.values()):
            self._apply_art(card)
        for coming in tuple(self._upcoming_cards):
            path = self._upcoming_art_paths.get(coming.item.art or "")
            if path is not None:
                self._show_upcoming_art(coming, path)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        if not self._unavailable_reported:
            self._unavailable_reported = True
            self._report_unavailable_games()
        if not self._built:
            self._built = True
            self.refresh()
        self._load_upcoming()
        self._art_started = True
        self._request_visible_art()

    def _load_upcoming(self) -> None:
        """Read the "Coming soon" list on every visit; its disk cache decides about the network.

        One read per start left the row, or a picture, missing until a restart after one visit
        without a network.
        """
        self._upcoming_art_requested -= self._upcoming_art_failed
        self._upcoming_art_failed.clear()
        for card in self._upcoming_cards:
            self._request_upcoming_art(card, missing_only=True)
        if self._upcoming_loading:
            return
        self._upcoming_loading = True
        from PyQt6.QtCore import QThreadPool

        task = CallTask(upcoming.load)
        task.signals.done.connect(self._on_upcoming_read)
        task.signals.failed.connect(self._on_upcoming_failed)
        QThreadPool.globalInstance().start(task)

    def set_installed_kinds(self, kinds: frozenset[str]) -> None:
        self._installed_kinds = frozenset(kinds)
        for card in self._cards.values():
            card.set_added(any(kind in self._installed_kinds for kind in card.kinds))

    def refresh(self) -> None:
        """Rebuild cards using the headless model's filtering and ordering."""
        if not self._built:
            return
        selected_tier = (
            self.tier_filter.currentText() if hasattr(self, "tier_filter") else "All tiers"
        )
        tier = selected_tier if selected_tier in ("Verified", "Experimental") else None
        query = self.search.text() if hasattr(self, "search") else ""
        games = store_games(installed_kinds=self._installed_kinds, query=query, tier=tier)
        whole = {}
        for full in store_games(installed_kinds=self._installed_kinds):
            for build in full.entries:
                whole[build.kind] = full
        self._clear_cards()
        for game in games:
            primary = game.primary
            shown = primary
            # Count the whole game's builds, not the ones the search left: a search that keeps
            # one build of a grouped game must still show it as the game (and "Added").
            if len(whole[primary.kind].entries) > 1:
                shown = replace(
                    primary,
                    title=game.title,
                    delivery_label=f"{len(whole[primary.kind].entries)} versions",
                    size_bytes=None,
                    installed=whole[primary.kind].installed,
                )
            # The card stands for the whole game, whatever the search or filter hides of it.
            kinds = tuple(entry.kind for entry in whole[primary.kind].entries)
            art = whole[primary.kind].primary
            card = StoreCard(
                shown,
                self._container,
                art_title=art.title,
                art_kind=art.kind,
                has_art=art.has_art,
                kinds=kinds,
            )
            card.activated.connect(self.entry_activated.emit)
            card.resized.connect(self._redecode.start)
            self._flow.addWidget(card)
            self._cards[primary.kind] = card
            for kind in kinds:
                self._card_for_kind[kind] = card
            self._apply_art(card)
        self._rebuild_upcoming()
        results = games
        self._flow.invalidate()
        self.results.setCurrentWidget(
            self.scroll if results or self._upcoming_cards else self.empty_label
        )
        if self._art_started:
            self._request_visible_art()

    def _on_upcoming_read(self, items) -> None:
        self._upcoming_loading = False
        if items != self._upcoming_items:  # an unchanged row keeps its cards and the focus
            self._on_upcoming_loaded(items)

    def _on_upcoming_loaded(self, items) -> None:
        self._upcoming_items = items
        self._rebuild_upcoming()
        self.results.setCurrentWidget(
            self.scroll if self._cards or self._upcoming_cards else self.empty_label
        )

    def _on_upcoming_failed(self, _message: str) -> None:
        self._upcoming_loading = False  # what is shown stays; the next visit tries again

    def _rebuild_upcoming(self) -> None:
        self._upcoming_cards.clear()
        while self._upcoming_flow.count():
            widget = self._upcoming_flow.takeAt(0).widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        # Compare with the whole catalog, regardless of the active search or tier.
        titles = {
            title.strip().casefold()
            for game in store_games()
            for title in (game.title, *(entry.title for entry in game.entries))
        }
        titles.update(title.strip().casefold() for _, title in unavailable_games())
        for item in self._upcoming_items:
            if item.title.strip().casefold() in titles:
                continue
            card = UpcomingCard(item, self._upcoming_container)
            card.resized.connect(self._redecode.start)
            self._upcoming_cards.append(card)
            self._upcoming_flow.addWidget(card)
            if item.art:
                self._request_upcoming_art(card)
        self.upcoming_row.setVisible(bool(self._upcoming_cards))
        self._order_tabs()

    def _order_tabs(self) -> None:
        """Follow the screen with Tab: search, filter, catalog cards, then the new row."""
        tail = self.tier_filter
        cards = list(self._cards.values())
        if cards:
            QWidget.setTabOrder(tail, cards[0])
            tail = cards[-1]
        for card in self._upcoming_cards:
            if card.item.link:
                QWidget.setTabOrder(tail, card)
                tail = card

    def _request_upcoming_art(self, card: UpcomingCard, *, missing_only: bool = False) -> None:
        item = card.item
        if item.art is None:
            return
        path = self._upcoming_art_paths.get(item.art)
        if path is not None:
            if not missing_only:
                self._show_upcoming_art(card, path)
            return
        if item.art in self._upcoming_art_requested:
            return
        self._upcoming_art_requested.add(item.art)
        slug = "upcoming-" + hashlib.sha256(item.art.encode()).hexdigest()[:20]

        def fetch() -> tuple[str, Any]:
            try:
                hosts = upcoming.art_hosts()
                return item.art, artwork.download(item.art, slug, "cover", allowed_hosts=hosts)
            except Exception:  # noqa: BLE001 - only a picture; the next visit asks again
                log.debug("upcoming art failed for %s", item.art, exc_info=True)
                return item.art, None

        task = CallTask(fetch)
        task.signals.done.connect(self._on_upcoming_art_fetched)
        from PyQt6.QtCore import QThreadPool

        QThreadPool.globalInstance().start(task)

    def _on_upcoming_art_fetched(self, result) -> None:
        url, path = result
        if not path:
            self._upcoming_art_failed.add(url)
            return
        self._upcoming_art_paths[url] = str(path)
        for current in self._upcoming_cards:
            if current.item.art == url:
                self._show_upcoming_art(current, str(path))

    def _show_upcoming_art(self, card: UpcomingCard, path: str) -> None:
        def apply(pixmap) -> None:
            if card in self._upcoming_cards:
                card.set_art(pixmap)

        size = card.art.size()
        self._images.request([path], size.width(), size.height(), apply, cover=True)

    def focus_search(self) -> None:
        self.search.setFocus()

    def focus_card(self, kind: str) -> None:
        """Focus the card for ``kind``; fall back to the search box when it is not shown."""
        card = self._card_for_kind.get(kind) or self._cards.get(kind)
        (card or self.search).setFocus()

    def visible_kinds(self) -> list[str]:
        return list(self._cards)

    def wait_for_images(self, timeout_ms: int = 5000) -> None:
        """Wait for queued art fetches and image decodes (tests and shutdown helpers)."""
        from PyQt6.QtCore import QCoreApplication, QElapsedTimer, QThreadPool

        timer = QElapsedTimer()
        timer.start()
        QThreadPool.globalInstance().waitForDone(timeout_ms)
        while timer.elapsed() < timeout_ms:
            QCoreApplication.processEvents()
            if not self._images.pending():
                break

    def _request_visible_art(self) -> None:
        from PyQt6.QtCore import QThreadPool

        pool = QThreadPool.globalInstance()
        for card in tuple(self._cards.values()):
            if not card.has_art or card.art_kind in self._art_requested:
                continue
            failed = self._art_failed_at.get(card.art_kind)
            if failed is not None and time.monotonic() - failed < COVER_RETRY_SECONDS:
                continue
            self._art_requested.add(card.art_kind)
            mine = any(kind in self._installed_kinds for kind in card.kinds)
            pool.start(_FetchArt(card.art_kind, card.art_title, self._art_signals, wide_too=mine))

    def renew_art(self) -> None:
        """Ask for the covers again, now that the current list of covers is here."""
        if self._art_requested:  # else the grid was not opened yet and asks by itself
            self._art_requested.clear()
            self._request_visible_art()

    def _on_art_fetched(self, kind: str, path: object) -> None:
        if not path:
            # Offline or a bad answer: forget the request, so a later refresh or visit asks again
            # once the backoff has passed.
            self._art_requested.discard(kind)
            self._art_failed_at[kind] = time.monotonic()
            return
        self._art_failed_at.pop(kind, None)
        self._art_paths[kind] = str(path)
        for card in tuple(self._cards.values()):
            if card.art_kind == kind:
                self._apply_art(card)

    def _apply_art(self, card: StoreCard) -> None:
        """Decode the fetched cover (if any) for ``card``."""
        path = self._art_paths.get(card.art_kind)
        if path is None:
            return

        def apply(pixmap) -> None:
            if card in self._cards.values():
                card.set_art(pixmap)

        size = card.art.size()
        self._images.request([path], size.width(), size.height(), apply, cover=True)

    def _clear_cards(self) -> None:
        self._cards.clear()
        self._card_for_kind.clear()
        while self._flow.count():
            item = self._flow.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()


__all__ = ["StoreCard", "StorePage"]
