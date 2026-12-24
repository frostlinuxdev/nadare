# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The library: compact covers, recent games and favourites.

The library is presentation only. It renders whatever profiles the config holds
and shows a state pill that the main window feeds with ``Status`` objects.

The card widgets live in :mod:`nadare.gui.library_cards` (#1601) and are imported
back here, so callers keep using ``nadare.gui.library``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core import gamefacts
from ..core.backends import Status
from ..core.profilenames import profile_display, profile_title
from .controls import ScrollHandle
from .game_order import game_sort_key, is_installed
from .images import ImageLoader
from .library_cards import (
    _BACKEND_LABELS,
    _FOCUS_RING,
    CARD_ART_H,
    CARD_HEIGHT,
    CARD_WIDTH,
    NEW_DAYS,
    RECENT_MAX,
    TILE_ART_H,
    TILE_HEIGHT,
    TILE_WIDTH,
    AddGameCard,
    CoverLabel,
    FlowLayout,
    GameCard,
    RecentTile,
    TileLayout,
    _ago,
    _drop_shadow,
    _elide_name,
    _is_new,
    _name_clear_of_play,
    _paint_scrim,
    _parse_stamp,
    _place_badge,
    _tile_text,
    backend_label,
    card_width_for,
    tile_width_for,
)
from .posters import PosterArt, landscape_first, portrait_first
from .rail import BrandWords
from .shadows import CastShadows
from .spotlight import Spotlight
from .theme import scaled, svg_icon


def display_title(name: str, profiles: dict[str, dict[str, Any]]) -> str:
    """Like :func:`profile_title`, plus the profile id when another profile shares it."""
    return profile_display(name, profiles.get(name) or {}, profiles)


def count_text(count: int, singular: str, plural: str | None = None) -> str:
    """``1 runner`` / ``3 runners`` instead of the ugly ``runner(s)``."""
    word = singular if count == 1 else (plural or singular + "s")
    return f"{count} {word}"


def profile_art_candidates(profile: dict[str, Any]) -> list[str]:
    """Artwork paths to try, in priority order. Never downloads anything.

    Ordering is by provenance: any user image beats an official one, which
    beats third-party scrapes (the old bug was a third-party profile cover
    hiding the publisher's official hero).  A cached publisher image is the
    last resort when nothing is recorded on the profile.
    """
    keys = ("custom_background", "cover", "hero", "thumb", "artwork")
    try:
        from ..core import artwork

        out = artwork.ordered_paths(profile, keys)
        base = artwork.slug(profile, profile.get("title"))
        for kind in ("cover", "hero", "cover-wide", "tile"):
            cached = artwork.cached(base, kind)
            if cached is not None and str(cached) not in out:
                out.append(str(cached))
        return out
    except Exception:  # noqa: BLE001 - absent cache/import is not fatal
        return []


def recent_art_candidates(profile: dict[str, Any]) -> list[str]:
    """Use recorded wide art and the store's cached cover-wide slot, without fetching."""
    from ..core import artwork

    paths = artwork.ordered_paths(profile, ("custom_background", "wide", "hero"))
    cached = artwork.cached(artwork.slug(profile, profile.get("title")), "cover-wide")
    if cached is not None:
        paths.append(str(cached))
    return list(dict.fromkeys(paths + profile_art_candidates(profile)))


def poster_candidates(profile: dict[str, Any]) -> list[str]:
    """Files for the game's poster: a cover the user chose, then upright art, then the rest."""
    from ..core import artwork

    everything = profile_art_candidates(profile) + recent_art_candidates(profile)
    chosen = artwork.art_source(profile).get("cover") == artwork.SOURCE_USER
    own = artwork.ordered_paths(profile, ("cover",)) if chosen else []
    return list(dict.fromkeys(own + portrait_first(everything)))


def game_menu(owner: Any, profile: str, ready: bool) -> QMenu:
    """Shared library and sidebar actions (#2525)."""
    menu = QMenu(owner)
    menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    if ready:
        menu.addAction("Play").triggered.connect(lambda: owner.play_game.emit(profile))
    menu.addAction("Open").triggered.connect(lambda: owner.open_game.emit(profile))
    menu.addAction("Uninstall or remove…").triggered.connect(
        lambda: owner.remove_game.emit(profile)
    )
    pinned = bool(owner._profiles.get(profile, {}).get("favourite"))
    menu.addAction("Remove from favourites" if pinned else "Add to favourites").triggered.connect(
        lambda: owner.favourite_toggled.emit(profile, not pinned)
    )
    return menu


class _Body(QWidget):
    """The scrolled page, with the search bar held at its top right and the name at its left."""

    SIDE, TOP, BAR = 32, 22, 420

    bar: QWidget | None = None
    brand: QWidget | None = None
    #: Off while the sidebar has the name itself.
    brand_wanted = True

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self.place()

    def place(self) -> None:
        if self.bar is not None:
            side = scaled(self.SIDE)
            width = min(scaled(self.BAR), self.width() - 2 * side)
            self.bar.setGeometry(self.width() - side - width, scaled(self.TOP), width, scaled(40))
            self.bar.raise_()
            if self.brand is not None:
                size = self.brand.sizeHint()
                top = scaled(self.TOP) + (scaled(40) - size.height()) // 2
                self.brand.setGeometry(side, max(0, top), size.width(), size.height())
                room = side + size.width() + scaled(16) <= self.bar.x()
                self.brand.setVisible(self.brand_wanted and room)
                self.brand.raise_()


def _but_played(shown: tuple) -> tuple:
    """A page signature without the time each game was last played."""
    rows, split = shown
    return tuple(row[:5] + row[6:] for row in rows), split


class LibraryPage(QWidget):
    """The last played games on top, then every game as a poster, with a search."""

    open_game = pyqtSignal(str)
    play_game = pyqtSignal(str)
    add_game = pyqtSignal()
    remove_game = pyqtSignal(str)
    favourite_toggled = pyqtSignal(str, bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        ensure_ready: Callable[[], None] | None = None,
        waiting: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        #: Main window hook: builds the deferred first grid before anyone reads the cards.
        self._ensure_ready = ensure_ready
        #: Whether the grid is still to be built, with every status known by then (#2806).
        self._waiting = waiting or (lambda: False)
        self._card_widgets: dict[str, GameCard] = {}
        #: The profiles and statuses the grid was last shown with, kept for sorting.
        self._profiles: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, Status] = {}
        #: Badge states of games with an install, update or repair under way ("installing",
        #: "waiting"...). The status probe says "not installed" until an install ends, so the
        #: running operation outranks it on the cards (user sim r2 item 5).
        self._busy: dict[str, str] = {}
        #: What the cards were last built from (see :meth:`_signature`), to skip a no-op rebuild.
        self._shown: tuple | None = None
        # Cover art is decoded off the GUI thread; cards show a placeholder first.
        self._images = ImageLoader(parent=self)
        #: Cards whose size changed; their covers are decoded again once resizing settles.
        self._art_dirty: dict[GameCard, tuple[str, str, dict[str, Any]]] = {}
        self._art_timer = QTimer(self)
        self._art_timer.setSingleShot(True)
        self._art_timer.setInterval(150)
        self._art_timer.timeout.connect(self._redecode_resized_art)

        self.recent_tiles: list[RecentTile] = []
        self._live: set[QWidget] = set()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        body = _Body()
        body.setObjectName("LibraryBody")
        page = QVBoxLayout(body)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(0)
        # The bar lies over the spotlight, and keeps its place when a search hides it.
        self.tool_bar = body.bar = QWidget(body)
        header = QHBoxLayout(self.tool_bar)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(scaled(10))
        self.search = QLineEdit()
        self.search.setObjectName("LibrarySearch")
        self.search.setPlaceholderText("Search your games")
        self.search.setAccessibleName("Search your games")
        self.search.setFixedHeight(scaled(40))
        self.search.addAction(
            svg_icon("search", scaled(17)), QLineEdit.ActionPosition.LeadingPosition
        )
        self.search.installEventFilter(self)
        self.search.textChanged.connect(self._filter)
        header.addWidget(self.search, 1)
        self.add_button = QPushButton("Add a game")
        self.add_button.setObjectName("LibraryAdd")
        self.add_button.setFixedHeight(scaled(40))
        self.add_button.clicked.connect(self.add_game.emit)
        header.addWidget(self.add_button)
        # The narrow sidebar has only the mark, so the name is here.
        self.brand = body.brand = BrandWords()
        self.brand.setObjectName("LibraryBrand")
        self.brand.setParent(body)
        # What lies under it still takes the clicks.
        self.brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._body = body
        self.spotlight = Spotlight(self._images)
        self.spotlight.open_requested.connect(self.open_game.emit)
        self.spotlight.play_clicked.connect(self.play_game.emit)
        self.recent_section, self._recent_flow = self.spotlight, self.spotlight.strip
        page.addWidget(self.spotlight)
        #: The bar's room at the top of a page without a spotlight.
        self._bar_room = QWidget()
        self._bar_room.setFixedHeight(scaled(_Body.TOP + 40))
        page.addWidget(self._bar_room)
        box = QVBoxLayout()
        box.setContentsMargins(scaled(_Body.SIDE), scaled(20), scaled(_Body.SIDE), scaled(40))
        box.setSpacing(scaled(34))
        page.addLayout(box, 1)
        # One grid until a status is known, then the installed games and the others (#1621).
        self.grid_section, self._container, self._flow = self._section("All games")
        self.grid_title = self.grid_section.title_label
        self.not_installed_section, self._rest_container, self._rest_flow = self._section(
            "Not installed"
        )
        self.not_installed_section.hide()
        # The strips start hidden until a refresh has tiles to show; a deferred first
        # refresh on a game page must not leave empty titled strips visible underneath.
        self.recent_section.hide()
        #: The installed games the grid was split by, or ``None`` while no status is known.
        self._split_shown: frozenset[str] | None = None
        box.addWidget(self.grid_section)
        box.addWidget(self.not_installed_section)
        self.no_matches = QLabel("No game matches")
        self.no_matches.setObjectName("LibraryMeta")
        self.no_matches.hide()
        box.addWidget(self.no_matches)
        self.empty_state = QWidget()
        empty = QVBoxLayout(self.empty_state)
        empty.setContentsMargins(0, scaled(60), 0, scaled(60))
        add = QPushButton("Add a game")
        self.empty_add = add
        self.subtitle = QLabel(
            f"No games yet. Click {add.text()} to open the Store and install your first one."
        )
        self.subtitle.setObjectName("Subtitle")
        self.subtitle.setWordWrap(True)
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.addWidget(self.subtitle)
        add.setObjectName("LibraryAdd")
        add.setFixedHeight(scaled(44))
        add.clicked.connect(self.add_game.emit)
        empty.addWidget(add, 0, Qt.AlignmentFlag.AlignHCenter)
        box.addWidget(self.empty_state)
        box.addStretch(1)
        holders = [self._container, self._rest_container]
        CastShadows(body, lambda: [art for h in holders for art in h.findChildren(PosterArt)])
        scroll = QScrollArea()
        scroll.setObjectName("LibraryScroll")
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Over the page: a bar beside it would shrink every poster once the list is long.
        self.scroll_handle = ScrollHandle(scroll)
        root.addWidget(scroll)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        bar = scaled(_Body.TOP + 40)
        self._body.place()
        self.spotlight.fit_to(self.height(), max(bar, self.brand.geometry().bottom() + 1))

    def show_brand(self, wanted: bool) -> None:
        """Nadare's name at the top left, for when the sidebar does not have it."""
        self._body.brand_wanted = wanted
        self._body.place()

    def _ensure_cards(self) -> None:
        ensure = self._ensure_ready
        if ensure is not None:
            ensure()

    @property
    def _cards(self) -> dict[str, GameCard]:
        """The grid's cards; a deferred grid builds itself when read from outside."""
        self._ensure_cards()
        return self._card_widgets

    @staticmethod
    def _section(title: str):
        section = QWidget()
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(scaled(14))
        row = QHBoxLayout()
        label = QLabel(title)
        label.setObjectName("LibrarySection")
        row.addWidget(label)
        row.addStretch(1)
        layout.addLayout(row)
        holder = QWidget()
        flow = TileLayout(holder)
        layout.addWidget(holder)
        section.title_label = label
        return section, holder, flow

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if (
            watched is self.search
            and event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Escape
        ):
            self.search.clear()
            return True
        return super().eventFilter(watched, event)

    def _filter(self, text: str = "") -> None:
        query = text.strip().casefold()
        for name, card in self._card_widgets.items():
            card.setVisible(query in name.casefold() or query in card._title.casefold())

        def any_shown(container: QWidget) -> bool:
            return any(
                c.parent() is container and not c.isHidden() for c in self._card_widgets.values()
            )

        split = self._split_shown is not None
        self.grid_section.setVisible(any_shown(self._container))
        self.not_installed_section.setVisible(split and any_shown(self._rest_container))
        self.recent_section.setVisible(bool(self.recent_tiles) and not query)
        self._bar_room.setVisible(self.recent_section.isHidden())
        self.no_matches.setVisible(
            bool(query) and not any(not c.isHidden() for c in self._card_widgets.values())
        )
        self._flow.invalidate()
        self._rest_flow.invalidate()

    def card_menu(self, profile: str) -> QMenu:
        """The right-click menu of a game card."""
        card = self._card_widgets.get(profile)
        return game_menu(self, profile, card is not None and card._ready)

    def _show_card_menu(self, profile: str, card: QWidget, pos: Any) -> None:
        """Show a card's menu, then let Qt delete it (one QMenu per right-click leaked; b175)."""
        menu = self.card_menu(profile)
        menu.popup(card.mapToGlobal(pos))

    # ---- population --------------------------------------------------------
    def refresh(
        self,
        profiles: dict[str, dict[str, Any]],
        statuses: dict[str, Status] | None = None,
    ) -> None:
        """Rebuild the grid from the config's profiles, with the ``statuses`` known so far.

        A keyboard user's place survives the rebuild: the card that had focus gets it back (#942).
        """
        self._profiles = profiles
        self._statuses.update(statuses or {})
        # A removed profile's status must not survive into a later profile with the same name.
        self._statuses = {
            name: status for name, status in self._statuses.items() if name in profiles
        }
        self._busy = {name: busy for name, busy in self._busy.items() if name in profiles}
        shown = self._signature(profiles)
        if shown == self._shown:
            return  # nothing a card shows changed: keep the cards and their decoded covers (#624)
        before = self._shown
        # Remembered only once the rebuild finished: a failed one must run again (#1207 b176).
        self._shown = None
        focused = QApplication.focusWidget()
        focused_card = next(
            (c for c in self._live if c is focused or (focused and c.isAncestorOf(focused))), None
        )
        focused_name = focused_card.profile if focused_card is not None else None
        focused_recent = isinstance(focused_card, RecentTile)
        if before is not None and _but_played(before) == _but_played(shown):
            # A game was started: building every card again froze the window (#2806).
            for name, card in self._card_widgets.items():
                card.set_played(profiles[name].get("last_played"))
            self._clear_recent()
            self._build_recent(profiles)
            self._filter(self.search.text())
            self._shown = shown
            if focused_recent:
                tile = next((t for t in self.recent_tiles if t.profile == focused_name), None)
                if tile is not None:
                    tile.setFocus()
            return
        self._clear()
        split = self._split(profiles)
        for name in self._ordered(profiles):
            profile = profiles[name]
            title = display_title(name, profiles)
            installed = split is None or name in split
            card = GameCard(
                name,
                title,
                str(profile.get("backend") or ""),
                None,
                favourite=bool(profile.get("favourite")),
                fallback_seed=title,
                parent=self._container if installed else self._rest_container,
                added_at=profile.get("added_at"),
                last_played=profile.get("last_played"),
            )
            card.clicked.connect(self.open_game.emit)
            card.play_clicked.connect(self.play_game.emit)
            card.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            card.customContextMenuRequested.connect(
                lambda pos, n=name, c=card: self._show_card_menu(n, c, pos)
            )
            shown_state = self._shown_state(name)
            if shown_state is not None:
                card.set_state(shown_state)
            (self._flow if installed else self._rest_flow).addWidget(card)
            self._card_widgets[name] = card
            self._live.add(card)
            self._request_art(name, card, title, poster_candidates(profile))
            card.resized.connect(
                lambda n=name, c=card, t=title, p=profile: self._art_resized(n, c, t, p)
            )

        self._build_recent(profiles)
        self._split_shown = split
        self.grid_title.setText("All games" if split is None else "Installed")
        self.empty_state.setVisible(not self._card_widgets)
        self._filter(self.search.text())
        # Not adjustSize(): while the page is hidden (a removal runs from the game
        # page) that shrinks the container to one card wide, and nothing re-flows it.
        self._flow.invalidate()
        self._rest_flow.invalidate()
        self._shown = shown
        if focused_recent:
            target = next((t for t in self.recent_tiles if t.profile == focused_name), None)
        else:
            target = self._card_widgets.get(focused_name)
        if target is not None:
            target.setFocus()

    def _ordered(self, profiles: dict[str, dict[str, Any]]) -> list[str]:
        """Game (profile) keys in the sidebar's order.

        A running game stays with the installed ones: starting a game from its card does not
        move the card (or rebuild the grid)."""

        def key(name: str) -> tuple[int, bool, str, str]:
            status = self._statuses.get(name)
            title = display_title(name, profiles)
            favourite = bool(profiles[name].get("favourite"))
            return game_sort_key(name, title, status, favourite=favourite, running_first=False)

        return sorted(profiles, key=key)

    def _split(self, profiles: dict[str, dict[str, Any]]) -> frozenset[str] | None:
        """The installed games, or ``None`` while no game's status is known (#1621)."""
        if not any(name in self._statuses for name in profiles):
            return None
        return frozenset(name for name in profiles if is_installed(self._statuses.get(name)))

    def _signature(self, profiles: dict[str, dict[str, Any]]) -> tuple:
        """Everything a card shows: order, section, title, kind and each art file with its mtime."""
        rows = []
        for name in self._ordered(profiles):
            profile = profiles[name]
            art = []
            candidates = profile_art_candidates(profile) + recent_art_candidates(profile)
            for path in dict.fromkeys(candidates):
                try:
                    stamp = os.stat(path).st_mtime_ns
                except OSError:
                    stamp = None
                art.append((path, stamp))
            rows.append(
                (
                    name,
                    display_title(name, profiles),
                    str(profile.get("backend") or ""),
                    tuple(art),
                    bool(profile.get("favourite")),
                    str(profile.get("last_played") or ""),
                    str(profile.get("added_at") or ""),
                )
            )
        return (tuple(rows), self._split(profiles))

    def _art_resized(self, name: str, card: GameCard, title: str, profile: dict[str, Any]) -> None:
        """Note a resized card; its cover is decoded at the new size once resizing stops."""
        self._art_dirty[card] = (name, title, profile)
        self._art_timer.start()

    def _redecode_resized_art(self) -> None:
        dirty, self._art_dirty = self._art_dirty, {}
        for card, (name, title, profile) in dirty.items():
            if card in self._live:
                self._request_art(name, card, title, poster_candidates(profile))

    def reload_art(self) -> None:
        """Draw the covers again from disk: newer ones arrived (the cards stay)."""
        for name, card in self._card_widgets.items():
            profile = self._profiles.get(name)
            if profile is not None:
                title = display_title(name, self._profiles)
                self._request_art(name, card, title, poster_candidates(profile))

    def _request_art(self, name: str, card: GameCard, title: str, candidates: list[str]) -> None:
        """Decode one cover in the background, then update its card if still shown."""
        size = card.art.size()

        def apply(pixmap) -> None:
            if card not in self._live or card.art.size() != size:
                return
            card.set_art(pixmap)

        width, height = size.width(), size.height()
        self._images.request(candidates, width, height, apply, cover=True)

    def _build_recent(self, profiles) -> None:
        played = [(name, p) for name, p in profiles.items() if _parse_stamp(p.get("last_played"))]
        played.sort(key=lambda row: _parse_stamp(row[1]["last_played"]), reverse=True)
        for name, profile in played[:RECENT_MAX]:
            tile = RecentTile(name, display_title(name, profiles), _ago(profile["last_played"]))
            tile.open_requested.connect(self.open_game.emit)
            tile.play_clicked.connect(self.play_game.emit)
            if (shown_state := self._shown_state(name)) is not None:
                tile.set_state(shown_state)
            self.recent_tiles.append(tile)
            self._live.add(tile)
            wide = landscape_first(recent_art_candidates(profile))
            self.spotlight.add(tile, wide)

            def apply(pixmap, tile=tile):
                if tile in self._live:
                    tile.set_art(pixmap)

            self._images.request(wide, scaled(376), scaled(212), apply, cover=True)
        self.spotlight.show_first()

    def wait_for_images(self, timeout_ms: int = 5000) -> None:
        """Wait for pending cover decodes (tests and shutdown helpers)."""
        self._images.wait(timeout_ms)

    def _clear_recent(self) -> None:
        self.spotlight.forget()
        for tile in self.recent_tiles:
            self._live.discard(tile)
        self.recent_tiles = []
        self._empty(self._recent_flow)

    @staticmethod
    def _empty(flow) -> None:
        while flow.count():
            item = flow.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _clear(self) -> None:
        self.spotlight.forget()
        self._card_widgets.clear()
        self.recent_tiles = []
        self._live.clear()
        self._art_dirty.clear()  # it would keep the removed cards until its timer fires
        for flow in (self._flow, self._rest_flow, self._recent_flow):
            self._empty(flow)

    # ---- state -------------------------------------------------------------
    def set_state(self, profile: str, state: str | Status, running: bool = False) -> None:
        if isinstance(state, Status) and self._waiting():
            self._statuses[profile] = state  # shown when the grid is built (#2806)
            return
        self._ensure_cards()
        if isinstance(state, Status) and profile in self._profiles:
            self._statuses[profile] = state
            if (
                self._ordered(self._profiles) != list(self._card_widgets)
                or self._split(self._profiles) != self._split_shown
            ):
                # The status changed the game's group or section. Only its place is new, so the
                # cards move; building them all again froze the window with many games.
                if not self._move_cards():
                    self.refresh(self._profiles)
                    return
        busy = self._busy.get(profile)
        if (
            busy is not None
            and not running
            and not (isinstance(state, Status) and gamefacts.is_running(state))
        ):
            state = busy
        card = self._card_widgets.get(profile)
        if card is not None:
            card.set_state(state, running)

        for tile in self.recent_tiles:
            if tile.profile == profile:
                tile.set_state(state, running)
                self.spotlight.sync(profile)

    def forget(self, profile: str) -> None:
        """Drop what is known of a removed game: a later one may get the same name."""
        self._statuses.pop(profile, None)
        self._busy.pop(profile, None)

    def _move_cards(self) -> bool:
        """Put the existing cards in the current order and sections; False when they are not
        the cards of the current games (then the grid has to be built)."""
        order = self._ordered(self._profiles)
        if self._shown is None or set(order) != set(self._card_widgets):
            return False
        split = self._split(self._profiles)
        focused = QApplication.focusWidget()
        for flow in (self._flow, self._rest_flow):
            while flow.count():
                flow.takeAt(0)
        cards = self._card_widgets
        for name in order:
            card = cards[name]
            installed = split is None or name in split
            container = self._container if installed else self._rest_container
            if card.parent() is not container:
                card.setParent(container)
            (self._flow if installed else self._rest_flow).addWidget(card)
        self._card_widgets = {name: cards[name] for name in order}
        self._split_shown = split
        self.grid_title.setText("All games" if split is None else "Installed")
        self._filter(self.search.text())
        self._order_tabs()
        rows = {row[0]: row for row in self._shown[0]}
        self._shown = (tuple(rows[name] for name in order), split)
        if focused is not None and self.isAncestorOf(focused):
            focused.setFocus()
        return True

    def _order_tabs(self) -> None:
        """Tab follows the cards on screen after they moved."""
        stops = [s for card in self._card_widgets.values() for s in (card, card.play_button)]
        grid = set(stops)
        before = self.search
        while (after := before.nextInFocusChain()) not in grid and after is not self.search:
            before = after
        for stop in stops:
            QWidget.setTabOrder(before, stop)
            before = stop

    def _shown_state(self, name: str) -> str | Status | None:
        """What a card for ``name`` shows: a running operation, else the last status."""
        busy = self._busy.get(name)
        return busy if busy is not None else self._statuses.get(name)

    def set_busy(self, profile: str, busy: str | None) -> None:
        """Show ``busy`` (a badge state such as "installing") on the game's cards, or
        go back to its last status when ``busy`` is None."""
        if busy:
            self._busy[profile] = busy
        elif self._busy.pop(profile, None) is None:
            return
        if self._waiting():
            return
        shown = self._shown_state(profile)
        shown = "unknown" if shown is None else shown
        card = self._card_widgets.get(profile)
        if card is not None:
            card.set_state(shown)
        for tile in self.recent_tiles:
            if tile.profile == profile:
                tile.set_state(shown)
                self.spotlight.sync(profile)

    def clear_states(self) -> None:
        for card in self._card_widgets.values():
            card.set_state("unknown", False)
        for tile in self.recent_tiles:
            tile.set_state("unknown", False)
            self.spotlight.sync(tile.profile)


__all__ = [
    "_BACKEND_LABELS",
    "_FOCUS_RING",
    "_ago",
    "_drop_shadow",
    "_elide_name",
    "_is_new",
    "_name_clear_of_play",
    "_paint_scrim",
    "_parse_stamp",
    "_place_badge",
    "_tile_text",
    "AddGameCard",
    "CARD_ART_H",
    "CARD_HEIGHT",
    "CARD_WIDTH",
    "CoverLabel",
    "FlowLayout",
    "GameCard",
    "LibraryPage",
    "NEW_DAYS",
    "RECENT_MAX",
    "RecentTile",
    "TILE_ART_H",
    "TILE_HEIGHT",
    "TILE_WIDTH",
    "TileLayout",
    "backend_label",
    "card_width_for",
    "count_text",
    "display_title",
    "profile_art_candidates",
    "profile_title",
    "recent_art_candidates",
    "tile_width_for",
]
