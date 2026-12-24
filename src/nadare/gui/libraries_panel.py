# SPDX-License-Identifier: GPL-3.0-or-later
"""The Libraries card: the folders Nadare installs games into, the way Steam lists them.

Add and Remove act at once (like Steam's storage manager), not on the Settings Save button.
Removing a library only forgets it; its games and files stay. Adding a library that already
holds Nadare games, or pressing Find games, offers to bring those games back.
"""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QThreadPool, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..core import backends, diskspace, libraries, steamstore
from ..core.catalogspecs import game_specs
from ..core.config import Config
from .dialog_layout import WrappedCheckBox, fit_dialog, make_scroll_body
from .drive_advice import (
    is_windows_library,
    linux_drive_hint,
    mark_label,
    windows_drive_tag,
    windows_drive_warning,
)
from .i18n import tr, tr_n
from .workers import CallTask

if TYPE_CHECKING:
    from ..core import gamefinder

log = logging.getLogger(__name__)


@dataclass
class LibraryRow:
    path: Path
    is_default: bool
    label: QLabel
    remove_button: QPushButton | None


def _free_text(path: Path, *, must_exist: bool = True) -> str:
    if must_exist and not path.is_dir():
        # free_bytes() climbs to the nearest existing folder: an unplugged drive would show
        # the free space of the disk it is mounted on. The default library is made on demand.
        return "folder not found (drive unplugged?)"
    try:
        return f"{diskspace.human_size(diskspace.free_bytes(path))} free"
    except (OSError, backends.BackendError):
        return "free space unknown"


@dataclass
class _Search:
    found: list[libraries.Candidate]
    guessed: list[libraries.Candidate]
    notes: list[str]
    #: Broken profiles whose game files exist in another folder, best copy first (#1293).
    repairs: dict[str, list[gamefinder.Copy]]
    origins: dict[Path, Path]


def _nothing_new(notes: list[str]) -> str:
    """"Nothing new", naming why folders were skipped when the scan knew (#1207 b167)."""
    skipped = [n for n in notes if ": skipped, " in n and "already in your Library" not in n]
    if not skipped:
        return "No new games were found in your libraries."
    first = skipped[0]
    more = f" (and {len(skipped) - 1} more; see the log)" if len(skipped) > 1 else ""
    return f"No new games were found in your libraries. One folder was skipped: {first}{more}"


def _look_for_games(
    config: Config, roots: list[Path] | None, *, automatic: bool = False
) -> _Search:
    """Only explicit searches walk directories and check for broken profiles."""
    from ..core import gamefinder, librarywalk

    raw_found: list[libraries.Candidate] = []
    notes: list[str] = []
    origins: dict[Path, Path] = {}
    every = roots or libraries.library_roots(config)
    specs = {} if automatic else {s.kind: s for s in game_specs()}
    for root in every:
        more, why = libraries.scan(config, root)
        for game in more:
            origins[game.game_dir] = root
            raw_found.append(game)
        notes += why
    reunited, pair_notes = libraries.reunite_pairs(raw_found)
    notes += pair_notes
    found = [librarywalk.describe(game, specs.get(game.kind)) for game in reunited]
    guessed: list[libraries.Candidate] = []
    repairs = {}
    if not automatic:
        for root in every:
            for guess in libraries.find_unmarked(config, root, specs.values()):
                origins[guess.game_dir] = root
                guessed.append(guess)
        repairs = gamefinder.repairs(config, specs.values())
    winners = gamefinder.best_candidates(found + guessed)
    marked = set(found)
    return _Search(
        [game for game in winners if game in marked],
        [game for game in winners if game not in marked],
        notes, repairs, origins,
    )


class LibrariesPanel(QWidget):
    """The list of libraries with Add library, Remove and Find games."""

    #: Names of the games brought back from a library (their config keys).
    games_added = pyqtSignal(list)
    #: Names of the games whose profile was pointed at a folder found elsewhere (#1293).
    games_repaired = pyqtSignal(list)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        choose: Callable[[list[tuple[str, bool]]], list[bool] | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._config: Config | None = None
        self._choose = choose or self._choose_box
        self._rows: list[LibraryRow] = []
        self._searching = False
        self._offered: set[tuple[str, Path]] = set()
        self._queued: list[Path] | None = None  # libraries added while a scan ran

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self._list = QVBoxLayout()
        self._list.setSpacing(6)
        layout.addLayout(self._list)

        buttons = QHBoxLayout()
        self.add_button = QPushButton("Add library…")
        self.add_button.setObjectName("GhostButton")
        self.add_button.setToolTip(
            "Pick a folder for games, for example on another drive. It may hold other "
            "files: Nadare puts games in a Nadare folder inside it."
        )
        self.add_button.clicked.connect(self._pick_folder)
        self.find_button = QPushButton("Find games")
        self.find_button.setObjectName("GhostButton")
        self.find_button.setToolTip(
            "Look for installed games in your libraries, including Wine and Steam folders."
        )
        self.find_button.clicked.connect(lambda: self.find_games_later())
        for button in (self.add_button, self.find_button):
            button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.message = QLabel("")
        self.message.setObjectName("Muted")
        self.message.setWordWrap(True)
        self.message.setVisible(False)
        layout.addWidget(self.message)

    # ---- state ----------------------------------------------------------------------------
    def load(self, config: Config) -> None:
        self._config = config
        self._rebuild()

    def rows(self) -> list[LibraryRow]:
        return list(self._rows)

    def _rebuild(self) -> None:
        while self._list.count():
            item = self._list.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        if self._config is None:
            return
        default = libraries.default_root()
        for root in libraries.library_roots(self._config):
            is_default = root == default
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 0, 0, 0)
            name = "Default library" if is_default else libraries.display_path(root)
            role_tag = (
                f"  ·  {tr('Game files only')}"
                if not is_default and libraries.library_role(self._config, root) == "game_files"
                else ""
            )
            windows = is_windows_library("" if is_default else root)
            drive_tag = f"  ·  {windows_drive_tag()}" if windows else ""
            label = QLabel(
                f"{name}{role_tag}{drive_tag}  ·  {_free_text(root, must_exist=not is_default)}"
            )
            label.setToolTip(f"{root}\n{windows_drive_warning()}" if windows else str(root))
            mark_label(label, windows)  # #2565
            label.setWordWrap(True)
            row.addWidget(label, 1)
            remove = None
            if not is_default:
                remove = QPushButton("Remove")
                remove.setObjectName("GhostButton")
                remove.setToolTip("Forget this library. Its games and files stay where they are.")
                remove.clicked.connect(lambda _c=False, r=root: self.remove(r))
                row.addWidget(remove)
            self._list.addWidget(line)
            self._rows.append(LibraryRow(root, is_default, label, remove))

    def _say(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))

    def _save(self, change: Callable[[Config], object]) -> str:
        """Apply ``change`` and save; on a failed save undo it. Returns an error or ``""``."""
        config = self._config
        if config is None:
            return "No settings are loaded."
        with config.locked():
            saved = config.data.get(libraries.CONFIG_KEY)
            before = list(saved) if isinstance(saved, list) else []
            try:
                change(config)
            except libraries.LibraryError as exc:
                return str(exc)
            try:
                config.save()
            except OSError as exc:
                config.data[libraries.CONFIG_KEY] = before
                return f"Could not save the settings: {exc}"
        return ""

    # ---- actions --------------------------------------------------------------------------
    def _pick_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Add library", str(Path.home()))
        if chosen:
            self.add_folder(chosen)

    def add_folder(self, path: str) -> str:
        """Add ``path`` as a library; returns the reason it was refused, or ``""``."""
        added: list[Path] = []
        error = self._save(
            lambda c: added.append(libraries.add_library(c, path, allow_game_files_only=True))
        )
        if error:
            self._say(error)
            return error
        is_game_only = bool(
            added
            and self._config is not None
            and libraries.library_role(self._config, added[0]) == "game_files"
        )
        has_game_only = is_game_only or (
            self._config is not None
            and any(
                libraries.library_role(self._config, r) == "game_files"
                for r in libraries.library_roots(self._config)
            )
        )
        if is_game_only:
            self._say(
                tr(
                    "Added {path} as game files only (Wine prefixes stay on a Linux drive).",
                    path=libraries.display_path(added[0]),
                )
                + " " + linux_drive_hint()
            )
        else:
            self._say("")
        self._rebuild()
        # Scan all configured libraries when a game-files-only library is involved so
        # reunite_pairs() can match halves across drives (#2517 A-13).
        self.find_games_later(None if has_game_only else added, quiet=True)
        return ""

    def remove(self, root: Path) -> None:
        error = self._save(lambda c: libraries.remove_library(c, root))
        if error:
            self._say(error)
            return
        self._say(f"Removed {root} from the libraries. Its games and files were not touched.")
        self._rebuild()

    @property
    def searching(self) -> bool:
        """True while Find games is looking through the libraries on a worker thread."""
        return self._searching

    def _snapshot(self) -> Config:
        """A private copy of the settings for a scan on another thread."""
        assert self._config is not None
        return self._config.snapshot()

    def rescan(self, config: Config) -> None:
        """Refresh known libraries without requiring Settings to have been opened."""
        self._config = config
        if not self._searching:
            self.find_games_later(quiet=True, automatic=True)

    def find_games_later(
        self, roots: list[Path] | None = None, *, quiet: bool = False, automatic: bool = False
    ) -> None:
        """Look through the libraries on a worker thread, then offer what was found.

        A library on a slow, remote or hung drive must not freeze the window: the scan reads
        every game folder. The question and the profile changes stay on the GUI thread.
        """
        if self._config is None:
            return
        if self._searching:
            # Look again when this scan ends: a library added meanwhile was not in its list
            # (round 5). ``[]`` means every library.
            if roots and self._queued != []:
                self._queued = [*(self._queued or []), *roots]
            elif not roots:
                self._queued = []
            return
        self._searching = True
        self.find_button.setEnabled(False)
        self._say("Looking for games in your libraries…")
        snapshot = self._snapshot()
        wanted = list(roots) if roots else None
        task = CallTask(lambda: _look_for_games(snapshot, wanted, automatic=automatic))
        task.signals.done.connect(lambda result: self._search_done(result, quiet, automatic))
        task.signals.failed.connect(self._search_failed)
        QThreadPool.globalInstance().start(task)

    def _search_finished(self) -> bool:
        """Re-enable Find games; False when the panel is already gone."""
        self._searching = False
        try:
            self.find_button.setEnabled(True)
        except RuntimeError:
            return False  # the Settings page was closed while the scan ran
        self._say("")
        return True

    def _search_done(self, search: _Search, quiet: bool, automatic: bool) -> None:
        if self._search_finished():
            if automatic:
                search.found = [
                    c for c in search.found if (c.kind, c.game_dir) not in self._offered
                ]
            self._offer(search, quiet=quiet)
            self._run_queued()

    def _run_queued(self) -> None:
        queued, self._queued = self._queued, None
        if queued is not None:
            self.find_games_later(queued or None, quiet=bool(queued))

    def _search_failed(self, error: str) -> None:
        if self._search_finished():
            log.warning("library scan failed: %s", error)
            self._say(f"Could not look through the libraries: {error}")
            self._run_queued()

    def find_games(self, roots: list[Path] | None = None, *, quiet: bool = False) -> list[str]:
        """Offer the games found in ``roots`` (all libraries by default); return added names.

        Runs the scan here, on the caller's thread. The buttons use :meth:`find_games_later`.
        """
        if self._config is None:
            return []
        return self._offer(_look_for_games(self._snapshot(), roots), quiet=quiet)

    def _offer(self, search: _Search, *, quiet: bool) -> list[str]:
        config = self._config
        if config is None:
            return []
        from ..core import gamefinder, relink

        for note in search.notes:
            log.info("library scan: %s", note)
        # Profiles may have changed while a worker scanned a copy: offer only games that
        # still have no profile.
        # A library removed while the worker scanned is no longer the user's: its games are
        # not offered (#1207 b168).
        # Added roots are stored resolved. Do not stat a removable drive on the GUI thread.
        current = {libraries.default_root()}
        current.update(
            Path(os.path.expanduser(entry["path"]))
            for entry in libraries._stored(config)
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        )

        def new(c: libraries.Candidate) -> bool:
            return (
                search.origins[c.game_dir] in current
                and (c.partner_dir is None or search.origins.get(c.partner_dir) in current)
                and c.kind not in steamstore.installed_kinds(config.profiles)
            )

        found = [c for c in search.found if new(c)]
        guessed = [c for c in search.guessed if new(c)]
        # A profile may have changed while a worker scanned a copy: keep only repairs that are
        # still broken. gamefinder.repairs never offers the profile's own folder back.
        repairs: dict[str, gamefinder.Copy] = {}
        for name, copies in search.repairs.items():
            profile = config.profiles.get(name)
            if (
                isinstance(profile, dict)
                and gamefinder.folders_missing(profile)
                and copies
                and (found_copy := gamefinder.best(copies)) is not None
            ):
                repairs[str(name)] = found_copy
        if not found and not guessed and not repairs:
            if not quiet:
                self._say(_nothing_new(search.notes))
            return []
        # A game with its manifest starts ticked; a guess (manifest gone, recognised by its
        # program) starts unticked and is never added unless the user ticks it. A repair of an
        # existing game starts ticked too: its profile points at files that are gone.
        offered = found + guessed
        repair_names = list(repairs)
        self._offered.update((c.kind, c.game_dir) for c in offered)

        def label(c: libraries.Candidate) -> str:
            version = f"  {c.version}" if c.version and len(c.version) <= 64 else ""
            if c.partner_dir is not None:
                return (
                    f"{c.title}{version}  (game files: {libraries.display_path(c.game_dir)}, "
                    f"Wine prefix: {libraries.display_path(c.partner_dir)})"
                    "  · confirm reuniting both folders"
                )
            text = f"{c.title}{version}  ({libraries.display_path(c.game_dir)})"
            if c.prefix and c.install_dir and c.prefix in c.install_dir.parents:
                text += f"  · use Wine prefix {libraries.display_path(c.prefix)}"
            return text

        # Reunited paired halves always start unticked so the player confirms explicitly (#2517).
        items = [(label(c), not c.needs_confirmation) for c in found]
        for game in guessed:
            note = "through Steam" if steamstore.app_id_of(game.kind) else "guessed, no Nadare file"
            items.append((f"{label(game)}  · {note}", False))
        items += [
            (
                f"{config.profiles[name].get('title') or name}  "
                f"({libraries.display_path(repairs[name].game_dir)})  · already in your "
                "Library: use this folder",
                True,
            )
            for name in repair_names
        ]
        picked = self._choose(items)
        if not picked:
            return []
        chosen = [c for c, keep in zip(offered, picked, strict=False) if keep]
        chosen_repairs = [
            (name, repairs[name])
            for name, keep in zip(repair_names, picked[len(offered):], strict=False)
            if keep
        ]
        if not chosen and not chosen_repairs:
            return []
        names: list[str] = []
        repaired: list[str] = []
        skipped: list[str] = []
        with config.locked():
            # A repair can add the folder's library; undo that too if the save fails.
            libraries_before = copy.deepcopy(config.data.get(libraries.CONFIG_KEY))
            profiles_before = {
                name: copy.deepcopy(config.profiles[name]) for name, _copy in chosen_repairs
            }
            for candidate in chosen:
                # One profile per game: two libraries may hold the same game, or one may have
                # been added while the question was open. The first one wins.
                if new(candidate):
                    names.append(libraries.adopt(config, candidate))
            for name, found_copy in chosen_repairs:
                try:
                    gamefinder.use(config, name, found_copy)
                except relink.RelinkError as exc:
                    skipped.append(f"{name}: {exc}")
                    continue
                repaired.append(name)
            try:
                config.save()
            except OSError as exc:
                for name in names:
                    config.remove_profile(name)
                for name, before in profiles_before.items():
                    current = config.profiles.get(name)
                    if isinstance(current, dict):
                        current.clear()
                        current.update(before)
                    else:
                        config.profiles[name] = before
                if libraries_before is None:
                    config.data.pop(libraries.CONFIG_KEY, None)
                else:
                    config.data[libraries.CONFIG_KEY] = libraries_before
                self._say(f"Could not save the settings: {exc}")
                return []
        parts = []
        if names:
            parts.append(tr_n("Added {n} games to your Library.", len(names)))
        if repaired:
            parts.append(
                f"Now using the folder found for {len(repaired)} "
                f"{'game' if len(repaired) == 1 else 'games'}."
            )
        if parts:
            self._say(" ".join(parts))
        if skipped:
            self._say("\n".join([self.message.text(), *skipped]).strip())
        if names:
            self.games_added.emit(names)
        if repaired:
            self.games_repaired.emit(repaired)
        return names + repaired

    def _choose_box(self, items: list[tuple[str, bool]]) -> list[bool] | None:
        """A list of found games with a checkbox each; ``None`` when cancelled."""
        dialog = _FoundGamesDialog(items, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return [box.isChecked() for box in dialog.boxes]


class _FoundGamesDialog(QDialog):
    """Tick the discovered library games to add to the Library."""

    def __init__(self, items: list[tuple[str, bool]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Games found")
        self._shown_once = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)

        heading = QLabel(self.windowTitle())
        heading.setObjectName("Title")
        heading.setWordWrap(True)
        layout.addWidget(heading)

        self._scroll, _body, body_layout = make_scroll_body(spacing=12)
        intro = QLabel("Nadare found these games in your libraries. Add the ticked ones?")
        intro.setWordWrap(True)
        body_layout.addWidget(intro)
        self.boxes: list[WrappedCheckBox] = []
        for label, checked in items:
            box = WrappedCheckBox(label)
            box.setToolTip(label)
            box.setChecked(checked)
            body_layout.addWidget(box)
            self.boxes.append(box)
        layout.addWidget(self._scroll, 1)

        buttons = QDialogButtonBox()
        add = buttons.addButton("Add", QDialogButtonBox.ButtonRole.AcceptRole)
        if add is not None:
            add.setObjectName("Primary")
        buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._fit_height()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self._fit_height(keep_width=self._shown_once)
        self._shown_once = True

    def _fit_height(self, *, keep_width: bool = False) -> None:
        fit_dialog(self, min_width=520, scroll=self._scroll, keep_width=keep_width)


__all__ = ["LibrariesPanel", "LibraryRow"]
