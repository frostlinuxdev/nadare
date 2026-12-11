# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace direct backend (``direct-silverpalace``, #1979).

The game installs from the publisher's own CDN: Nadare's index publishes the game's file
list (see :mod:`nadare.core.sources.silverpalace`), and every file is checked by size and
MD5, so Verify and Repair fetch only the files that differ and an update fetches only the
files that changed.

The game only runs when the publisher's launcher starts it (it passes a new key each time),
so Play opens that launcher on its Start Game button (see
:mod:`nadare.core.silverpalace_launcher`). Nadare points it at the game folder through the
launcher's binding file and the game's ``SDKGamedata/Version/game.conf.dat``. When the
launcher updates the game itself, Nadare records the version it installed instead of taking
the files back to an older list, and refuses Update and Repair while the launcher is open.

An install the publisher's launcher made is adopted where it is: point the game folder at
it (the folder holding ``SilverPalaceClient.exe``); its version shows from that file, and an
Update or Verify checks the files instead of downloading them again.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date
from pathlib import Path
from typing import Any

from ..core import atomicfile, directdl, process, silverpalace_launcher
from ..core.backends import BackendError, Option
from ..core.diskspace import human_size
from ..core.gameversion import version_older
from ..core.sources import silverpalace
from ..core.strinova_launcher import version_key
from .direct import DirectBackend, game_subdir, publish_game_exports
from .launcher_guard import PublisherLauncherGuard
from .wine import profile_setting

log = logging.getLogger(__name__)

#: Measured on 1.0.0.0: 1,336 files, downloaded one by one (no archives).
INSTALLED_BYTES = 45_171_374_458

#: What the game itself downloads into its folder at first start (#2405), measured on
#: 1.0.0.0 with one voice language: 41 packs. Nadare does not download these.
GAME_PACK_BYTES = 11_235_216_182

#: The game process the top-level program starts; Play and Stop follow both.
SHIPPING_EXE = "SilverPalaceClient-Win64-Shipping.exe"


class SilverPalaceBackend(PublisherLauncherGuard, DirectBackend):
    kind = "direct-silverpalace"
    game_tag = silverpalace.GAME_TAG
    display_name = "Silver Palace"
    install_subdir = game_subdir("SilverPalace")
    direct_exe = silverpalace.GAME_EXE
    launcher_names = (direct_exe, SHIPPING_EXE)
    first_frame_process_names = (SHIPPING_EXE,)
    #: Play and Stop follow the game; the launcher that started it may stay open.
    game_process_names = (direct_exe, SHIPPING_EXE)
    #: The game can close and come back (a patch from the launcher, a restart for a setting);
    #: the launcher is closed only once the game stays gone this long.
    game_closed_grace_seconds = 30.0
    #: Its updater: the launcher is not closed while it patches the game.
    launcher_patcher_names = ("Update.exe",)
    # The game unpacks its first-start packs under its folder and refuses a destination seen
    # through Z: (error 108): give the folder a drive of its own (#2405).
    game_drive_letter = "d"
    #: The launcher and its updater, which patch the game folder while they run.
    launcher_process_names = (
        silverpalace_launcher.LAUNCHER_APP,
        silverpalace_launcher.LAUNCHER_EXE,
        "Update.exe",
    )
    #: Off by default, as with its launcher (#2077): the game runs on the umu path.
    sandbox_default_on = False
    download_size_hint = INSTALLED_BYTES
    #: The finished folder holds the game's own packs too (#2405); as the peak, it also
    #: wins over a checked file list's total, which leaves the packs out.
    install_size_hint = INSTALLED_BYTES + GAME_PACK_BYTES
    install_space_hint = INSTALLED_BYTES + GAME_PACK_BYTES
    #: Unreal Engine 5 (DX12 through vkd3d); no display workaround verified yet.
    default_display = "x11"
    imported_version_reader = staticmethod(silverpalace.read_game_version)
    plan_factory = staticmethod(silverpalace.resolve)
    options = DirectBackend.options + (
        Option(
            "manifest_index",
            "File list index",
            "text",
            "Another index for the game's file list (URL or path); empty uses Nadare's.",
            advanced=True,
        ),
    )
    page_notice = (
        f"About {human_size(INSTALLED_BYTES)}, downloaded from the publisher's servers; the "
        f"game adds about {human_size(GAME_PACK_BYTES)} at first start. Play "
        "opens the publisher's launcher; press Start Game there. The game ships the "
        "publisher's anti-cheat.",
        "https://silverpalace.elementagames.com/",
        "Publisher's site",
    )

    def plan_kwargs(self) -> dict[str, Any]:
        return {"manifest_index": silverpalace.configured_manifest(self.ctx.profile)}

    def _version_record_extra(self, manifest: Any) -> dict[str, Any]:
        extra = getattr(manifest, "extra", None) or {}
        args = extra.get("launch_args") if hasattr(extra, "get") else None
        return {"launch_args": list(args)} if args else {}

    def _record_synced_version(self, manifest: Any) -> None:
        super()._record_synced_version(manifest)
        self._write_game_conf(str(manifest.version))
        self._write_binding()

    def _write_binding(self) -> None:
        """Point the launcher at the game folder, in a prefix that exists already."""
        if not (self.prefix() / "drive_c").is_dir():
            return  # Play creates the prefix and writes it then
        try:
            silverpalace_launcher.write_binding(self.prefix(), self.install_dir())
        except silverpalace_launcher.SilverPalaceLauncherError as exc:
            log.debug("%s: %s", self.display_name, exc)

    def _write_game_conf(self, version: str) -> None:
        """Write the launcher's version file; the first install date is kept."""
        folder = self.install_dir()
        before = silverpalace.read_game_conf(folder) or {}
        installed = before.get("GameInstallTime") or date.today().isoformat()
        text = silverpalace.game_conf_text(
            version, silverpalace_launcher.game_folder_path(self.prefix(), folder), installed
        )
        # The game can write its folder: a link inside it must not carry this write outside.
        step = folder.joinpath(*silverpalace.GAME_CONF).parent
        while step != folder:
            if step.is_symlink():
                log.debug("%s: not writing the version file through %s", self.display_name, step)
                return
            step = step.parent
        try:
            atomicfile.write(
                folder.joinpath(*silverpalace.GAME_CONF), text, mode=0o644, make_parent=True
            )
        except OSError as exc:
            # A read-only game folder must not turn a finished sync into a failure.
            log.debug("%s: could not write the game's version file: %s", self.display_name, exc)

    # ------------------------------------------------------------ Play through the launcher
    def launch(self) -> int:
        try:
            return super().launch()
        finally:
            # The launcher may have updated the game while it ran: follow it now, so the
            # page and the next Play agree with the files.
            self._adopt_after_launcher_exit()
            self._warn_if_launcher_moved()

    def _warn_if_launcher_moved(self) -> None:
        """Say so when the player pointed the launcher at another folder (#1979).

        Play points it back at this game's folder. With the Sandbox on, a folder outside the
        game's was private to that run: a download there is gone.
        """
        try:
            named = silverpalace_launcher.bound_folder(self.prefix())
            ours = (
                silverpalace_launcher.game_folder_path(self.prefix(), self.install_dir()),
                # the Z: form older Nadare wrote
                silverpalace.windows_path(self.prefix(), self.install_dir(), drives=False),
            )
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never fail a launch
            log.debug("%s: could not read the launcher's binding: %s", self.display_name, exc)
            return
        if named is None or any(silverpalace_launcher.same_folder(named, o) for o in ours):
            return
        if getattr(self, "_moved_binding_told", None) == named:
            return  # said at the launcher's exit already
        self._moved_binding_told = named
        self.info(
            f"{self.display_name}: the launcher was set to another game folder ({named}). "
            f"Nadare plays from {self.install_dir()} and points the launcher back there; "
            "files the launcher downloaded elsewhere are not used, and with the Sandbox on "
            "they are not kept after the game closes"
        )

    def _adopt_after_launcher_exit(self, *, own_operation: bool = False) -> str | None:
        try:
            return self._adopt_launcher_version(own_operation=own_operation)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never fail a launch
            log.debug("%s: could not read the launcher's version: %s", self.display_name, exc)
            return None

    def _refresh_published_version(self) -> None:
        # Record a launcher update first, or the page keeps offering it as an update.
        self._adopt_after_launcher_exit()
        super()._refresh_published_version()

    def verify(self, quick: bool = False):
        # The launcher patches the game folder while it is open; a check then reports files
        # it is replacing as damaged, and Repair would undo its work (#1979).
        if self._launcher_running() or self._running_elsewhere():
            raise BackendError(f"Close the {self.display_name} launcher before checking files", 8)
        return super().verify(quick=quick)

    def repair(self) -> None:
        # A launcher update not yet recorded would let Repair put the older files back.
        self._adopt_after_launcher_exit(own_operation=True)
        super().repair()

    def _nothing_installed(self) -> bool:
        """No game and no sync of Nadare's to resume: the page offers Install.

        A version file left there alone guards nothing, and refusing would leave no way out.
        """
        exe = self.install_dir() / self.direct_exe
        return not exe.is_file() and not self._install_incomplete()

    def _refuse_downgrade(self, plan_version: object) -> None:
        # A stray version file in an empty folder must not refuse every Install (#1979).
        if self._nothing_installed():
            return
        super()._refuse_downgrade(plan_version)
        # The launcher may have updated the game past Nadare's record (#1979), also while an
        # update of Nadare's own stopped half way (Play still runs the launcher then).
        found = silverpalace.read_game_version_floor(self.install_dir())
        if found is not None and version_older(plan_version, found):
            raise BackendError(
                f"{self.display_name}: the download information offers {plan_version}, which is "
                f"older than {found}, the version the publisher's launcher installed. Nothing "
                "was changed; try again later or update Nadare."
            )

    def update(self) -> None:
        adopted = self._adopt_after_launcher_exit(own_operation=True)
        if adopted is not None:
            latest = self._read_latest()
            published = version_key(latest["version"]) if latest else None
            have = version_key(adopted)
            if published is not None and have is not None and published <= have:
                # The launcher already brought the published version; Verify still checks it.
                self.info(f"{self.display_name} is already at {adopted}; nothing to update")
                return
        super().update()

    def _launcher_version_ahead(self) -> str | None:
        """The launcher's version file, when it is newer than the version Nadare recorded.

        Only over a record Nadare made itself, and never for an unfinished install.
        """
        if self._install_incomplete() or not (self.install_dir() / self.direct_exe).is_file():
            return None  # nothing installed to record a version for
        recorded = (self._read_version_file() or {}).get("version")
        known = version_key(recorded)
        found = silverpalace.read_game_version(self.install_dir())
        have = version_key(found)
        if known is None or have is None or have <= known:
            return None
        return found

    def _launcher_busy(self, *, own_operation: bool = False) -> bool:
        # Update and Repair adopt inside their own operation; only another one counts then.
        return (
            (not own_operation and process.operation_in_progress(self.ctx.name))
            or self._launcher_running()
            or self._running_elsewhere()
        )

    def _adopt_launcher_version(self, *, own_operation: bool = False) -> str | None:
        """Record the version the launcher updated the game to; ``None`` when nothing changed.

        Left alone while the launcher is open (it may still be patching) or a Nadare
        operation runs; the next Play or the launcher's exit reads it again.
        """
        newer = self._launcher_version_ahead()
        if newer is None or self._launcher_busy(own_operation=own_operation):
            return None
        try:
            with directdl.install_lock(self.install_dir()):
                busy = self._launcher_busy(own_operation=own_operation)
                if self._launcher_version_ahead() != newer or busy:
                    return None
                # The published launch arguments belonged to the older version.
                self._write_version_file(newer, self.game_tag)
                try:
                    self._move_latest_forward(newer)
                except OSError as exc:
                    log.debug("%s: published version not moved: %s", self.display_name, exc)
        except directdl.DirectError:
            return None
        except OSError as exc:
            log.debug("%s: could not record the launcher's version: %s", self.display_name, exc)
            return None
        self.info(
            f"{self.display_name}: the publisher's launcher updated the game to {newer}; "
            "Nadare now records that version"
        )
        return newer

    def _move_latest_forward(self, version: str) -> None:
        """Keep the page from offering an older published version as an update."""
        latest = self._read_latest()
        published = version_key(latest["version"]) if latest else None
        wanted = version_key(version)
        if latest is None or published is None or wanted is None or published >= wanted:
            return
        atomicfile.write(
            self._latest_path(), json.dumps({**latest, "version": version}), make_parent=True
        )

    def _ensure_game_drive(self) -> None:
        # The launcher and its binding live inside the prefix: create it before Play writes
        # there. Only launch() calls this hook.
        if not self._uses_profile_program() and not (self.prefix() / "drive_c").is_dir():
            self._ensure_prefix()
        super()._ensure_game_drive()

    def _uses_profile_program(self) -> bool:
        return bool(
            profile_setting(self.ctx.profile, "exe_name")
            or profile_setting(self.ctx.profile, "launch_exe")
        )

    def _direct_argv(self, target: Path) -> list[str]:
        if self._uses_profile_program():
            return super()._direct_argv(target)  # the user's own choice of program
        version = self._adopt_launcher_version() or (self._read_version_file() or {}).get(
            "version"
        )
        folder = self.install_dir()
        conf = folder.joinpath(*silverpalace.GAME_CONF)
        found = version_key(silverpalace.read_game_version(folder))
        wanted = version_key(version)
        # Without the file the launcher offers to download the game again. One Nadare cannot
        # read (a newer launcher's form) is left alone: writing an older version over it
        # would make the launcher patch the game again (#1979).
        missing = not os.path.lexists(conf)
        if wanted is not None and (missing or (found is not None and found < wanted)):
            self._write_game_conf(str(version))
        self._warn_if_launcher_moved()
        try:
            silverpalace_launcher.write_binding(self.prefix(), folder)
            launcher = silverpalace_launcher.ensure_launcher(
                self.prefix(),
                data_dir=self._data_dir(),
                emit=self.ctx.emit,
                cancel=self.ctx.cancel,
            )
        except silverpalace_launcher.SilverPalaceLauncherError as exc:
            raise BackendError(f"cannot prepare the Silver Palace launcher: {exc}") from exc
        if (self._extra_args("launch_args") or self.launch_extra_args()) and not getattr(
            self, "_ignored_args_logged", False
        ):
            self._ignored_args_logged = True
            self.info(
                f"{self.display_name}: launch arguments are ignored while the publisher's "
                "launcher starts the game"
            )
        self.info(f"{self.display_name}: opening the publisher's launcher; press Start Game")
        return [str(launcher), silverpalace_launcher.SHORTCUT_ARG]

    def launch_extra_args(self) -> list[str]:
        """The launch arguments the publisher's server gave with the installed version."""
        record = self._read_version_file() or {}
        args = record.get("launch_args")
        if not isinstance(args, list):
            return []
        return [a for a in args if isinstance(a, str) and a]


publish_game_exports(__name__, globals())
