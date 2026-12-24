# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The questions asked before a game action starts (unofficial build, download size, repair,
notices).

Split out of :mod:`nadare.gui.main_window`; the code is unchanged.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import os
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QMessageBox,
    QProgressDialog,
)

from ...core import backends as core_backends
from ...core import (
    diskspace,
    gamefacts,
    gamerunner,
    libraries,
    location,
    newplace,
    operation_policy,
    paths,
    relink,
    runnerindex,
    runners,
)
from ...core.catalogspecs import PREFIX_ONLY_KINDS
from ...core.config import Config, profile_value
from ...core.events import Cancel
from ...core.gamefacts import primary_operation
from .. import i18n
from ..notice import AccountNoticeDialog, HoldDialog
from ..quick_install import QuickInstallDialog
from .shared import (
    DOWNLOAD_CONFIRM_BYTES,
)

log = logging.getLogger("nadare.gui.main_window")

#: Operations that must not run until the account notice is acknowledged.
NOTICE_OPERATIONS = operation_policy.operations_with("gui_notice")

#: Operations before which the one-time "unofficial launcher" notice is shown.
UNOFFICIAL_OPERATIONS = frozenset({"install", "login", "launch"})


def download_folder(kind: str, data: Mapping[str, Any]) -> str:
    """The folder a fresh install's files go to, for the free-space question (#1229).

    Prefix games (CZN, launcher games such as NIKKE) keep their files in the prefix;
    the others in their game folder; without either, Nadare's own folder. A configured
    folder goes through the backend, which knows where it really installs (#W4-F8).
    """
    in_prefix = kind in PREFIX_ONLY_KINDS or kind.startswith("launcher-")
    prefix = location._setting(data, "prefix")
    install = location._setting(data, "install_dir")
    if in_prefix:
        return prefix or str(paths.profiles_dir())
    if install or prefix:
        try:
            config = Config()
            config.data["profiles"] = {"profile": {**data, "backend": kind}}
            backend = core_backends.create("profile", config)
            folder = getattr(backend, "install_dir", None)
            if callable(folder):
                return str(folder())
        except (core_backends.BackendError, OSError, TypeError, ValueError):
            log.debug("%s: could not resolve the backend install folder", kind, exc_info=True)
    return install or str(paths.profiles_dir())


PLAY_CHECK_MS = 3000


@dataclasses.dataclass(frozen=True)
class _InstallFacts:
    """What the install window says of one install choice."""

    where: str
    free: str
    summary: str
    #: The whole download and the space it needs, before what is already here.
    download: int
    space: int
    space_error: core_backends.BackendError | None


def _choice_value(
    option: core_backends.Option, data: Mapping[str, Any], backend: core_backends.GameBackend
) -> str:
    """The saved install choice, read as the backends read it, else the backend's default."""
    value = str(profile_value(data, option.key, "") or "").strip().lower()
    if value in {choice[1] for choice in option.choices or ()}:
        return value
    default = getattr(backend, "option_default", None)
    return str(default(option) if callable(default) else option.default)


class ConfirmMixin:
    """Mixin for :class:`MainWindow`; see the module text."""

    def _on_game_action(self, operation: str, profile: str | None = None) -> None:
        if profile is None:
            profile = self._current_profile
        if not profile:
            return
        if operation in {
            "install",
            "update",
            "repair",
            "remake_prefix",
            "uninstall",
        } and self.predownloads.is_busy(profile):
            self._show_predownload_error(
                profile, "Wait for the predownload to finish, or stop it first."
            )
            return
        if not self._confirm_action(profile, operation):
            return
        started = self._start(profile, operation)
        if not started and operation == "status" and profile == self._current_profile:
            # RETRY disabled the button expecting a status; give it back when the
            # request could not start (another operation owns the profile).
            previous = self._snapshot(profile).get("status")
            if previous is not None:
                self.game.set_status(previous)

    def _confirm_action(self, profile: str, operation: str) -> bool:
        """The notices and download questions every operation on ``profile`` asks first."""
        if operation == "launch" and not self._confirm_hold(profile):
            return False
        if operation == "install" and self._fresh_install(profile):
            # The one install sheet carries the notices itself (#1605).
            return self._confirm_download(profile)
        if operation in NOTICE_OPERATIONS and self._needs_notice(profile):
            if not self._confirm_notice(profile):
                return False
        if operation in UNOFFICIAL_OPERATIONS and not self._confirm_unofficial(profile):
            return False
        if operation == "repair" and not self._confirm_repair(profile):
            return False
        if operation == "login":
            from ..signin_offer import confirm_signin

            if not confirm_signin(self, self.config, profile):
                return False
        if operation != "launch":
            return True
        # After the update check: an update can be what makes a newer runner necessary.
        check = runnerindex.start_check(self.config.data)
        ready = self._play_current(profile)
        return self._finish_pin_check(profile, check, wait=ready) and (
            ready and self._confirm_runner(profile))

    def _finish_pin_check(
        self, profile: str, check: runnerindex.PlayCheck | None, *, wait: bool = True
    ) -> bool:
        """Take the runner check's answer, or play on without it; False: do not start.

        Started before the game's own update check, so both share one wait (#2609).
        """
        if check is None:
            return True
        if wait and not check.done.is_set():
            self._wait_before_play(profile, check.done)
        self._collect_pin_check(check)
        return profile in self.config.profiles and not self._auto_exiting()

    def _collect_pin_check(self, check: runnerindex.PlayCheck) -> None:
        """Show what the check found; the thread itself never touches the window."""
        if not check.done.is_set():
            self._startup_timer(1000, lambda: self._collect_pin_check(check))
        elif check.changes and not self._auto_exiting():
            self._show_runner_pin_updated(check.changes)

    def _wait_before_play(self, profile: str, done: threading.Event) -> bool:
        """Show "Checking for updates…" until ``done``, Skip or the time limit; True when done."""
        dialog = QProgressDialog(i18n.tr("Checking for updates…"), i18n.tr("Skip"), 0, 0, self)
        dialog.setWindowTitle(self._game_title(profile))
        timer = QTimer(dialog)
        timer.timeout.connect(lambda: dialog.accept() if done.is_set() else None)
        timer.start(30)
        QTimer.singleShot(PLAY_CHECK_MS, dialog.reject)
        dialog.exec()
        timer.stop()
        dialog.deleteLater()
        return done.is_set()

    def _confirm_runner(self, profile: str) -> bool:
        """Say before Play that the game needs a newer runner or another family (#2609).

        The player's choice changes only when they say so; "Play anyway" holds for this session.
        """
        data = self.config.profiles.get(profile) or {}
        behind = gamerunner.needs_newer(data)
        other = None if behind else gamerunner.needs_family(data, self.config.data)
        if behind:
            build, tag = behind
            family = runners.runner_family(build)
        elif other:
            build, family, tag = other
        else:
            return True
        if os.environ.get("NADARE_ASSUME_NOTICES"):
            return True
        accepted = self.__dict__.setdefault("_old_runner_accepted", set())
        if (profile, build, tag) in accepted:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        game = self._game_title(profile)
        if other:
            box.setWindowTitle(i18n.tr("Another runner needed"))
            box.setText(
                i18n.tr("{game} needs {family}, not {build}.",
                        game=game, family=runners.RUNNERS[family].name, build=build)
            )
            box.setInformativeText(
                i18n.tr("This game was tested with {tag} and may not start or run correctly on "
                        "another runner.", tag=tag)
            )
        else:
            box.setWindowTitle(i18n.tr("Runner too old"))
            box.setText(
                i18n.tr("{game} needs a newer runner than {build}.", game=game, build=build)
            )
            box.setInformativeText(
                i18n.tr("This game is set to {build}. It was tested with {tag} and may not start "
                        "or run correctly on an older one.", build=build, tag=tag)
            )
        switch = box.addButton(i18n.tr("Use recommended runner"), QMessageBox.ButtonRole.AcceptRole)
        anyway = box.addButton(i18n.tr("Play anyway"), QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(switch)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is anyway:
            accepted.add((profile, build, tag))
            return True
        return clicked is switch and self._follow_recommended_runner(profile, family)

    def _follow_recommended_runner(self, profile: str, family: str | None) -> bool:
        """Make the profile follow ``family``; the launch then gets its recommended build."""
        data = self.config.profiles.get(profile)
        if data is None or family is None:
            return False
        try:
            with self.config.locked():
                before = copy.deepcopy(data)
                gamerunner.follow_default(data, family, self.config.data)
                try:
                    self.config.save()
                except OSError:
                    data.clear()
                    data.update(before)
                    raise
        except OSError as exc:
            QMessageBox.critical(
                self,
                i18n.tr("Launch blocked"),
                i18n.tr("Could not save this choice: {error}", error=exc),
            )
            return False
        return True

    def _quick_version(self, profile: str) -> str | None:
        """Bound Play's wait even when a publisher's resolver blocks in network I/O."""
        cancel = Cancel()
        answer = Future()
        config = self.config

        def check():
            try:
                backend = core_backends.create(profile, config, cancel=cancel)
                backend.ctx.game_page = backend.ctx.version_only = True
                backend.check_update()
                if cancel.cancelled or backend.ctx.published_at is None:
                    answer.set_result(None)
                    return
                status = backend.status()
                answer.set_result((backend.ctx.published_at, status))
            except Exception as exc:  # noqa: BLE001 - Play works offline
                log.debug("Play update check failed: %s", exc)
                answer.set_result(None)

        dialog = QProgressDialog(i18n.tr("Checking for updates…"), i18n.tr("Skip"), 0, 0, self)
        dialog.setWindowTitle(self._game_title(profile))
        timer = QTimer(dialog)
        timer.timeout.connect(lambda: dialog.accept() if answer.done() else None)
        timer.start(30)
        QTimer.singleShot(PLAY_CHECK_MS, dialog.reject)
        threading.Thread(target=check, daemon=True).start()
        accepted = dialog.exec()
        timer.stop()
        dialog.deleteLater()
        cancel.cancel()
        if not accepted or not answer.done() or answer.result() is None:
            return None
        stamp, status = answer.result()
        if profile not in self.config.profiles or self._auto_exiting():
            return None
        # Play only checks the published version, even on the game page (#2583).
        self._full_check_running.discard(profile)
        self._on_result(profile, "check_update", stamp)
        self._on_result(profile, "status", status)
        return status.data.get("latest_version", "") if gamefacts.update_available(status) else ""

    def _show_play_update(self) -> None:
        if not self._play_updates:
            self.play_update_banner.hide_banner()
            return
        profile = next(reversed(self._play_updates))
        self.play_update_banner.show_message(
            i18n.tr("Updating {game}. It will start when ready.", game=self._game_title(profile)),
            i18n.tr("Cancel"),
            dismissible=False,
        )

    def _forget_play_update(self, profile: str) -> bool:
        if profile not in self._play_updates:
            return False
        del self._play_updates[profile]
        self._show_play_update()
        return True

    def _cancel_play_update(self) -> None:
        if self._play_updates:
            self._cancel_with_choice(next(reversed(self._play_updates)))

    def _play_current(self, profile: str) -> bool:
        status = self._snapshots.get(profile, {}).get("status")
        if (not status or status.state != "installed" or gamefacts.update_available(status)
                or not self._version_due(profile, time.time())
                or self._auto_playing() or self.controller.is_busy(profile)
                or self.controller.paused_operation(profile) or self.predownloads.is_busy(profile)):
            return True
        self._checking_play = True
        try:
            version = self._quick_version(profile)
            if profile not in self.config.profiles or self._auto_exiting():
                return False
            if version is None:
                self._version_failed(profile)
                return True
            if not version:
                return True
            if self._confirm_action(profile, "update") and self._start(profile, "update"):
                self._play_updates[profile] = None
                self._show_play_update()
            return False
        finally:
            self._checking_play = False

    def _confirm_hold(self, profile: str) -> bool:
        """Ask before starting a game the maintainers marked dangerous (#805)."""
        from ...core import holds

        data = self.config.profiles.get(profile) or {}
        # The window thread must never wait on the network: use the memo or saved copy.
        known = holds.known()
        # One backend may carry more than one hold: ask for each, remembering every answer,
        # otherwise accepting one would only uncover the next and Play could never start.
        for _ in range(holds.MAX_HOLDS + 1):
            hold = holds.blocking_hold(
                self.config, profile, str(data.get("backend") or ""), holds=known
            )
            if hold is None:
                return True
            if HoldDialog(hold, self).exec() != QDialog.DialogCode.Accepted:
                return False
            try:
                with self.config.locked():
                    had_override = "hold_override" in data
                    previous = data.get("hold_override")
                    data["hold_override"] = holds.acknowledge(data, hold.id)
                    try:
                        self.config.save()
                    except OSError:
                        # Nothing was persisted, so the in-memory answer must not stand:
                        # a retry has to ask again instead of starting the game silently.
                        if had_override:
                            data["hold_override"] = previous
                        else:
                            data.pop("hold_override", None)
                        raise
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    i18n.tr("Launch blocked"),
                    i18n.tr("Could not save this choice: {error}", error=exc),
                )
                return False
        return False  # the list kept producing new ids: do not start unacknowledged

    def _library_play(self, profile: str) -> None:
        """Card Play runs the game page's launch checks (#765); otherwise open the page."""
        if profile not in self.config.profiles:
            return
        ready = (
            profile not in self._busy
            and not self.controller.is_paused(profile)
            and primary_operation(self._snapshot(profile).get("status")) == "launch"
        )
        if not ready:
            self.open_game(profile)
            return
        if not self._confirm_action(profile, "launch"):
            return
        self._start(profile, "launch")
        self.open_game(profile)

    def _on_remake_prefix_requested(self, profile: str) -> None:
        """Confirm from Settings, return to the game page and rebuild the prefix."""
        if profile not in self.config.profiles:
            return
        if self.predownloads.is_busy(profile):
            self._show_predownload_error(
                profile, "Wait for the predownload to finish, or stop it first."
            )
            return
        if not self._confirm_remake_prefix(profile):
            return
        if not self._confirm_action(profile, "remake_prefix"):
            return
        self.open_game(profile)
        self._start(profile, "remake_prefix")

    def _confirm_remake_prefix(self, profile: str) -> bool:
        if os.environ.get("NADARE_ASSUME_NOTICES"):
            return True
        answer = QMessageBox.question(
            self,
            "Rebuild Wine prefix",
            f"Rebuild the Wine prefix for {self._game_title(profile)}? Nadare moves "
            "the current one aside (it is kept), creates a fresh one and sets Windows "
            "components up again. Your game files are kept. Nothing is deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    # ---- unofficial-launcher notice and download size ------------------------
    def _backend_kind(self, profile: str) -> str:
        return str((self.config.profiles.get(profile) or {}).get("backend") or "")

    def _unofficial_accepted(self) -> bool:
        """Whether the one-time unofficial notice was accepted (#1605: once for the app).

        Older versions asked once per game type and kept a list of kinds; an answer for
        any game counts, so such a config is rewritten to the one app-wide value.
        """
        acked = self.config.data.get("unofficial_notice_ack")
        if acked is True:
            return True
        if isinstance(acked, list) and acked:
            self._remember_unofficial()
            return True
        return False

    def _confirm_unofficial(self, profile: str) -> bool:
        """Tell the user once for the app that Nadare is unofficial."""
        kind = self._backend_kind(profile)
        if not core_backends.unofficial_notice(kind) or os.environ.get("NADARE_ASSUME_NOTICES"):
            return True
        if self._unofficial_accepted():
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Before you continue")
        box.setText("Nadare is an unofficial launcher")
        box.setInformativeText(core_backends.UNOFFICIAL_NOTICE)
        box.setStandardButtons(QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Ok)
        box.button(QMessageBox.StandardButton.Ok).setText("I understand, continue")
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Ok:
            return False
        self._remember_unofficial()
        return True

    def _fresh_install(self, profile: str) -> bool:
        """Whether ``profile`` has nothing installed yet (a fresh download, not a RESUME)."""
        status = self._snapshot(profile).get("status")
        if status is None:
            return True
        if getattr(status, "state", "") not in ("not_installed", ""):
            return False
        return not (getattr(status, "data", None) or {}).get("incomplete")

    def _kept_bytes(self, profile: str) -> int:
        """Bytes of a game that lost files which Install keeps; 0 for a plain fresh install."""
        status = self._snapshot(profile).get("status")
        return int((getattr(status, "data", None) or {}).get("kept_bytes") or 0)

    def _install_facts(self, profile: str, config: Config, kept: int | None) -> _InstallFacts:
        """What Install would download with ``config``, and whether that fits.

        ``kept`` is the page's own figure for files already here; ``None`` asks the backend.
        """
        kind = self._backend_kind(profile)
        data = config.profiles.get(profile) or {}
        size = core_backends.download_size_hint(kind)
        where = download_folder(kind, data)
        backend = core_backends.create(profile, config)
        space_error: core_backends.BackendError | None = None
        space: int | None = None
        try:
            checked = diskspace.install_space(backend)
        except core_backends.BackendError as exc:
            # The same rule the CLI uses; the question says so, and Download cannot proceed.
            # The peak hint still explains why a smaller download needs more free space.
            space_error = exc
            checked = None
            space = core_backends.install_space_hint(kind)
            if core_backends.install_choice(kind) is not None:
                size = space = diskspace.install_estimate(backend) or size
        if checked is not None:
            space, path = checked
            where = str(path)
            live = getattr(backend, "published_install_sizes", None)
            sizes = live() if callable(live) else None
            if sizes is not None and sizes[0] > 0:
                # The resolved plan the background check weighed (#1967). Free space stays the
                # install check's figure, which keeps a declared peak when larger (#2374).
                size = sizes[0]
                space = max(int(space or 0), sizes[1])
            elif core_backends.install_choice(kind) is not None:
                size = space  # the profile's quality, not the generic hint, is the download
        try:
            free = f"{diskspace.human_size(diskspace.free_bytes(where))} free"
        except (OSError, core_backends.BackendError):
            free = "free space unknown"
        download, need = int(size or 0), int(space or 0)
        if kept is None:
            measure = getattr(backend, "kept_install_bytes", None)
            kept = int(measure()) if callable(measure) else 0
        if kept and size:
            # The space check above already counts these files; the text must too (#2580).
            left = max(0, int(size) - kept)
            what = "only the missing or damaged files"
            if left:
                what = f"about {diskspace.human_size(left)}"
            summary = f"Download: {what}; {diskspace.human_size(kept)} is already here."
            size, space = left, max(0, int(space or 0) - kept)
        else:
            summary = (
                f"Download: about {diskspace.human_size(size)}."
                if size
                else "Download size unknown."
            )
        if (
            space
            and size
            and space > size
            and diskspace.human_size(space) != diskspace.human_size(size)
        ):
            summary += (
                f" Keep about {diskspace.human_size(diskspace.free_needed(space))} free"
                " while it installs."
            )
        if space_error is not None:
            summary += f"\n{space_error.message}"
        return _InstallFacts(where, free, summary, download, need, space_error)

    def _save_install_choice(self, profile: str, key: str, value: str) -> bool:
        """Store what the install window picked; without it Install would fetch the old one."""
        data = self.config.profiles.get(profile)
        if data is None:
            return False
        missing = object()
        previous = data.get(key, missing)
        try:
            with self.config.locked():
                data[key] = value
                self.config.save()
        except OSError as exc:
            if previous is missing:
                data.pop(key, None)
            else:
                data[key] = previous
            QMessageBox.warning(self, i18n.tr("Install"), f"Could not save your choice: {exc}")
            return False
        return True

    def _library_now(self, profile: str) -> Path | None:
        """The library the game's folder is in now; None for a folder of the player's own."""
        data = self.config.profiles[profile]
        folder = location.game_folder(data, profile)
        if folder is None:  # no record of who made it: the layout still names the library
            raw = profile_value(data, "install_dir") or profile_value(data, "prefix")
            folder = Path(str(raw)).expanduser().parent if raw else None
        return libraries.library_of_game_dir(folder) if folder is not None else None

    def _other_libraries(self, profile: str) -> list[tuple[str, str]]:
        """The Library list for a game already in the Library: where it goes now, then others."""
        here = self._library_now(profile)
        if here is None:
            label = i18n.tr("Current folder")
        elif here == libraries.default_root():
            label = i18n.tr("Default library")
        else:
            label = libraries.display_path(here)
        others = [
            (text, root)
            for text, root in self._library_choices()
            if root and Path(root).resolve() != here
        ]
        return [(label, ""), *others]

    def _save_place(self, profile: str, place: newplace.Place) -> bool:
        """Save the folder picked in the install window; False: say why and start nothing."""
        try:
            newplace.commit(self.config, profile, place)
        except (relink.RelinkError, OSError) as exc:
            text = str(exc)
            if isinstance(exc, OSError):
                text = i18n.tr("Could not save the install folder: {error}", error=exc)
            QMessageBox.warning(self, i18n.tr("Install"), text)
            return False
        self.refresh_library()
        return True

    def _confirm_download(self, profile: str) -> bool:
        """One sheet for a fresh install: size, unofficial and account notices (#1605)."""
        if not self._fresh_install(profile):
            return True  # already installed, or RESUME: only what is missing is fetched
        if os.environ.get("NADARE_ASSUME_NOTICES"):
            # The switch covers the unofficial and download-size questions only; the
            # account notice is still the user's own acknowledgement, as it was before.
            if not self._needs_notice(profile):
                return True
            return self._confirm_notice(profile)
        kind = self._backend_kind(profile)
        data = self.config.profiles.get(profile) or {}
        asked = core_backends.install_choice(kind)
        option = asked[0] if asked else None
        kept = self._kept_bytes(profile)
        # By choice (WuWa's quality) and picked folder ("": where the game goes now).
        facts: dict[tuple[str, str], _InstallFacts] = {}
        saved = picked = ""
        try:
            if option is None:
                facts["", ""] = self._install_facts(profile, self.config, kept)
            else:
                backend = core_backends.create(profile, self.config)
                saved = picked = _choice_value(option, data, backend)
                facts[saved, ""] = self._install_facts(profile, self.config, kept)
        except core_backends.BackendError as exc:
            log.warning("%s: install refused: %s", profile, exc.message)
            self._set_side_status(exc.message)
            return False
        shown = facts[saved, ""]
        show_unofficial = core_backends.unofficial_notice(kind) and not self._unofficial_accepted()
        notice = (self._notice_for(profile) or "") if self._needs_notice(profile) else ""
        if (
            shown.space_error is None
            and not show_unofficial
            and not notice
            and shown.download < DOWNLOAD_CONFIRM_BYTES
            and shown.space < DOWNLOAD_CONFIRM_BYTES
        ):
            return True
        sizes: dict[str, int] = {}
        if asked is not None and option is not None:
            sizes = dict(asked[1])
            for _label, value in option.choices or ():
                if (value, "") not in facts:
                    config = self.config.snapshot()
                    config.profiles[profile][option.key] = value
                    try:
                        facts[value, ""] = self._install_facts(profile, config, None)
                    except core_backends.BackendError as exc:
                        log.warning("%s: cannot size %s: %s", profile, value, exc.message)
                        continue
                if facts[value, ""].download:
                    sizes[value] = facts[value, ""].download
            option = dataclasses.replace(
                option,
                default=saved,
                choices=tuple(c for c in option.choices or () if (c[1], "") in facts),
            )

        place: newplace.Place | None = None

        def pick(value: str) -> None:
            nonlocal picked
            picked = value

        def describe(chosen: str | None) -> tuple[str, str, str]:
            """What Install means in the ``chosen`` folder; nothing is saved here."""
            nonlocal place, shown
            target = newplace.plan(self.config, profile, chosen) if chosen else None
            key = (picked, str(target.home) if target is not None else "")
            if key not in facts:
                config = self.config.snapshot()
                if option is not None:
                    config.profiles[profile][option.key] = picked
                if target is not None:
                    newplace.point_at(config, profile, target)
                try:
                    facts[key] = self._install_facts(profile, config, None)
                except core_backends.BackendError as exc:
                    raise relink.RelinkError(exc.message) from exc
            place, shown = target, facts[key]
            return shown.where, shown.free, shown.summary

        movable = not kept and newplace.can_change(self.config, profile)
        here = self._library_now(profile) if movable else None

        def library_for(chosen: str) -> str:
            """The Library entry a picked folder means; "" is where the game goes now."""
            library = newplace.library_for(self.config, profile, chosen)
            return "" if here is not None and library == here else str(library)

        dialog = QuickInstallDialog(
            self._game_title(profile),
            notice=core_backends.UNOFFICIAL_NOTICE if show_unofficial else "",
            account_notice=notice,
            describe=describe,
            change_location=movable,
            libraries=self._other_libraries(profile) if movable else None,
            library_for=library_for if movable else None,
            parent=self,
            choice=option,
            choice_sizes=sizes,
            on_choice=pick,
        )

        def allow_install() -> None:
            dialog.install_button.setEnabled(shown.space_error is None)

        allow_install()
        if dialog.choice_combo is not None:
            dialog.choice_combo.currentIndexChanged.connect(lambda _index: allow_install())
        dialog.folder_changed.connect(allow_install)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if shown.space_error is not None:
            log.warning("%s: install refused: %s", profile, shown.space_error.message)
            self._set_side_status(shown.space_error.message)
            return False
        if not accepted:
            return False
        if place is not None and not self._save_place(profile, place):
            return False
        if option is not None and picked != saved:
            if not self._save_install_choice(profile, option.key, picked):
                return False
        if notice and not self._remember_account_notice(profile):
            return False
        if show_unofficial:
            self._remember_unofficial()
        return True

    def _confirm_repair(self, profile: str) -> bool:
        """Ask once before a repair, which may re-download a lot of data."""
        if os.environ.get("NADARE_ASSUME_NOTICES"):
            return True
        answer = QMessageBox.question(
            self,
            "Repair files",
            f"Repair {self._game_title(profile)}? Nadare re-checks every game file "
            "and re-downloads the ones that are missing or damaged. "
            # Repair syncs to the publisher's current files (an older version is not
            # offered for download), so an update that is out is installed too (#1310 W6-5).
            "If an update is out, Repair installs it too. "
            "This can download a lot of data.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    # ---- account notice ----------------------------------------------------
    def _notice_for(self, profile: str) -> str | None:
        """The backend's account notice, or ``None`` when it has none."""
        data = self.config.profiles.get(profile)
        if not data:
            return None
        try:
            backend = core_backends.get(str(data.get("backend") or ""))
        except core_backends.BackendError:
            return None
        notice = getattr(backend, "account_notice", None)
        return str(notice) if notice else None

    def _needs_notice(self, profile: str) -> bool:
        data = self.config.profiles.get(profile)
        if not data or bool(data.get("accept_account_notice", False)):
            return False
        return self._notice_for(profile) is not None

    def _confirm_notice(self, profile: str) -> bool:
        """Show the modal; persist the ack only when the user continues."""
        notice = self._notice_for(profile)
        if not notice:
            return True
        dialog = AccountNoticeDialog(notice, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        data = self.config.profiles[profile]
        try:
            with self.config.locked():
                data["accept_account_notice"] = True
                self.config.save()
        except OSError as exc:
            data["accept_account_notice"] = False
            QMessageBox.critical(self, "Account notice", f"Could not save config: {exc}")
            return False
        return True
