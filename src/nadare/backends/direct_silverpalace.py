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
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from ..core import (
    atomicfile,
    directdl,
    graphicsapi,
    process,
    silverpalace_direct,
    silverpalace_launcher,
    stopstate,
)
from ..core.backends import BackendError, Option, Status
from ..core.config import as_bool
from ..core.diskspace import human_size
from ..core.gameversion import version_older
from ..core.sources import silverpalace, silverpalace_rhi
from ..core.strinova_launcher import version_key
from . import graphics_api
from .direct import DirectBackend, game_subdir, publish_game_exports
from .graphics_api import GraphicsApiMixin
from .launcher_guard import PublisherLauncherGuard
from .wine import profile_setting
from .winegame import OlderFileList

log = logging.getLogger(__name__)

#: Measured on 1.0.0.0: 1,336 files, downloaded one by one (no archives).
INSTALLED_BYTES = 45_171_374_458

#: What the game itself downloads into its folder at first start (#2405), measured on
#: 1.0.0.0 with one voice language: 41 packs. Nadare does not download these.
GAME_PACK_BYTES = 11_235_216_182

#: The game process the top-level program starts; Play and Stop follow both.
SHIPPING_EXE = "SilverPalaceClient-Win64-Shipping.exe"

#: Set to 0 to keep Silver Palace but always open the publisher's launcher (#1979).
#: The per-game switch for the direct start (Settings, "Start without the launcher").
DIRECT_OPTION = "direct_start"
#: A game that refuses the handoff still starts, then quits about 10 s later (measured on
#: 1.0.0.0); one that closes this soon after it appeared is treated as refused.
DIRECT_EARLY_EXIT_SECONDS = 30.0
#: How often the direct start looks for the game while it runs.
DIRECT_POLL_SECONDS = 0.5
#: Desktop notifications when Play falls back to the publisher's launcher.
DIRECT_REFUSED_NOTICE = (
    "The game refused the direct start, so the official launcher is open instead: press "
    "Start Game there. Start without the launcher is now turned off in this game's settings."
)
DIRECT_FAILED_NOTICE = (
    "The game could not be started directly, so the official launcher is open instead: "
    "press Start Game there."
)


class SilverPalaceBackend(GraphicsApiMixin, PublisherLauncherGuard, DirectBackend):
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
    page_options = (DIRECT_OPTION,)
    options = DirectBackend.options + (
        Option(
            DIRECT_OPTION,
            "Start without the launcher",
            "bool",
            "Most players should leave this on so Play starts the game directly. "
            "Turn it off to open the publisher's launcher each time you press Play. "
            "If the game refuses to start directly, Nadare turns this off automatically.",
            default=True,
        ),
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
        f"game adds about {human_size(GAME_PACK_BYTES)} at first start. Play starts the "
        "game without the publisher's launcher (a setting turns that off). The game ships "
        "the publisher's anti-cheat.",
        "https://silverpalace.elementagames.com/",
        "Publisher's site",
    )

    def plan_kwargs(self) -> dict[str, Any]:
        return {"manifest_index": silverpalace.configured_manifest(self.ctx.profile)}

    def _recorded_version(self) -> str | None:
        version = (self._read_version_file() or {}).get("version")
        return version if isinstance(version, str) and version else None

    def plan(self) -> directdl.Plan:
        # The game patches itself past the list (#2405): Repair, Update and Check game files
        # leave the pack files it replaced, and its own Version.txt, to it.
        plan = super().plan()
        # A check or a refused sync can see a different list before the next background
        # refresh. The page re-probes local status and needs the actual list version.
        if self._list_version() != plan.version:
            try:
                self._write_latest(plan.version, self._published_sizes(plan))
            except OSError as exc:
                log.debug("%s: could not cache the file list version: %s", self.display_name, exc)
        left = silverpalace.leave_to_game(
            plan, self.install_dir(), recorded=self._recorded_version()
        )
        if left is not plan:
            log.info(
                "%s: the game patched itself to %s; %d list files are left to it",
                self.display_name,
                silverpalace.read_patched_version(self.install_dir()),
                len(left.keep_paths) - len(plan.keep_paths),
            )
        return left

    def _missing_files_to_name(self, missing: list[str]) -> list[str]:
        found = silverpalace.read_patched_version(self.install_dir())
        recorded = self._recorded_version()
        if found is None or recorded is None or not version_older(recorded, found):
            return missing
        return [
            path
            for path in missing
            if not path.startswith(silverpalace.GAME_PACKS_DIR)
            and path != silverpalace.GAME_VERSION_FILE
        ]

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
        # A timed Play probe may outlive its caller. Only the page adopts local files.
        if not self.ctx.version_only:
            self._adopt_after_launcher_exit()
        super()._refresh_published_version()

    def _installed_version(self) -> str | None:
        # Version.txt can advance for a pack-only patch (#2405). Only the record and
        # the launcher's game.conf.dat describe the installed game binaries.
        recorded = self._recorded_version()
        known = silverpalace.version_floor(recorded) or recorded
        found = silverpalace.read_game_version_floor(self.install_dir())
        if found and (version_key(known) is None or version_older(known, found)):
            return found
        return known

    def _list_version(self) -> str | None:
        latest = self._read_latest()
        if not latest:
            return None
        return latest.get("file_list_version", latest["version"])

    def status(self) -> Status:
        status = super().status()
        if status.state == "error" or self._nothing_installed():
            return status
        published = self._list_version()
        offered = silverpalace.version_floor(published)
        if offered and version_key(status.version) and not version_older(status.version, offered):
            status.data["update_available"] = False
            status.data.pop("latest_version", None)
        if version_older(offered, status.version):
            note = f"File list {published} is older than game {status.version}."
            status.data.update(can_update=False, can_repair=False, older_file_list=note)
            if status.data.get("incomplete"):
                status.message = f"Installation incomplete. {note}"
            else:
                status.message = f"{note} Wait or update Nadare. {status.message}".strip()
        return status

    def verify(self, quick: bool = False):
        # The launcher patches the game folder while it is open; a check then reports files
        # it is replacing as damaged, and Repair would undo its work (#1979).
        if self._launcher_running() or self._running_elsewhere():
            raise BackendError(f"Close the {self.display_name} launcher before checking files", 8)
        if self._install_incomplete() and (installed := self._installed_version()):
            # Keep the marker, but do not suggest resuming with a list sync will refuse.
            blocked = version_older(silverpalace.version_floor(self._list_version()), installed)
            try:
                self._refuse_downgrade(self.plan().version)
            except OlderFileList as exc:
                message = exc.check_message
            except BackendError:
                if blocked:
                    raise
                return super().verify(quick=quick)
            else:
                if not blocked:
                    return super().verify(quick=quick)
                message = "The file list has caught up. Resume to finish the installation."
            return {"outcome": "nothing_to_verify", "quick": quick, "message": message}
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
        offered = silverpalace.version_floor(plan_version) or plan_version
        installed = self._installed_version()
        if version_older(offered, installed):
            raise OlderFileList(
                f"{self.display_name}: the download information offers {plan_version}, which is "
                f"older than the installed {installed}. Nothing was changed. "
                "Wait for the list to catch up, update Nadare or use the publisher's launcher.",
                plan_version,
                installed,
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
        # Moving the display version must not make an older list usable for Repair.
        latest.setdefault("file_list_version", latest["version"])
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

    # ---------------------------------------------------------------- direct start (#1979)
    def _direct_start_enabled(self) -> bool:
        """The Settings switch; off keeps Play on the publisher's launcher."""
        value = profile_setting(self.ctx.profile, DIRECT_OPTION, True)
        return as_bool(value, default=True) is not False

    def _launch_direct(self) -> int:
        """Start the game through the handoff; if that does not hold, open the launcher.

        A refused handoff does not fail fast: the game process starts, shows nothing and
        quits on its own about 10 s later. So the launcher opens when the game never
        appeared, or when it closed within :data:`DIRECT_EARLY_EXIT_SECONDS` of appearing.
        The time before it appears (creating the prefix, fetching the launcher) does not
        count. A Stop or a cancel is the player's choice and never opens the launcher.
        """
        if not self._direct_start_enabled():
            self.info(
                f"{self.display_name}: Start without the launcher is off; "
                "opening the publisher's launcher"
            )
            self._direct_mode = "launcher"
            return self._run_direct_launch()

        self._direct_mode = "direct"
        request = stopstate.path(self.prefix())
        first_seen: list[float] = []
        last_seen: list[float] = []
        saw_request: list[bool] = []
        stop = threading.Event()

        def watch() -> None:
            while not stop.wait(DIRECT_POLL_SECONDS):
                if not saw_request and request.exists():
                    saw_request.append(True)
                if self._game_pids():
                    now = time.monotonic()
                    if not first_seen:
                        first_seen.append(now)
                    last_seen[:] = [now]

        watcher = threading.Thread(target=watch, name="sp-direct-watch", daemon=True)
        watcher.start()
        try:
            code = self._run_direct_launch()
        finally:
            stop.set()
            watcher.join(timeout=2.0)
        # Stop removes the request this launch saved; a cancel is the window's own Stop.
        if self.ctx.cancel.cancelled or (saw_request and not request.exists()):
            return code
        if not first_seen:
            # The switch stays on: a Wine or setup problem can cause this once.
            reason = "the direct start did not reach the game"
            notice = DIRECT_FAILED_NOTICE
        elif last_seen[0] - first_seen[0] < DIRECT_EARLY_EXIT_SECONDS:
            reason = (
                "the game closed right after starting (the direct start was not accepted); "
                "Start without the launcher is now off"
            )
            notice = DIRECT_REFUSED_NOTICE
            self.ctx.set(DIRECT_OPTION, False)
        else:
            return code
        # The launcher appears where the game was expected: say why on the desktop too.
        self.info(f"{self.display_name}: {reason}; opening the publisher's launcher", notify=notice)
        self._direct_mode = "launcher"
        return self._run_direct_launch()

    def _run_direct_launch(self) -> int:
        """One Play attempt with whichever argv :meth:`_direct_argv` builds now."""
        return super()._launch_direct()

    def _handoff_argv(self, target: Path) -> list[str]:
        """The helper command that recreates the launcher's launch handoff."""
        try:
            # Only the constants are needed, but the launcher has to be unpacked first; this
            # is the same preparation Play does on the launcher route, without opening it.
            silverpalace_launcher.ensure_launcher(
                self.prefix(),
                data_dir=self._data_dir(),
                emit=self.ctx.emit,
                cancel=self.ctx.cancel,
            )
        except silverpalace_launcher.SilverPalaceLauncherError as exc:
            raise silverpalace_direct.HandoffError(
                f"cannot prepare the publisher's launcher: {exc}"
            ) from exc
        app = silverpalace_direct.find_launcher_app(self.prefix())
        if app is None:
            raise silverpalace_direct.HandoffError("the publisher's launcher is not unpacked")
        try:
            constants = silverpalace_direct.extract_constants(app.read_bytes())
        except OSError as exc:
            raise silverpalace_direct.HandoffError(f"cannot read the launcher: {exc}") from exc
        folder = self._prepare_folder()
        data_dir = self._data_dir()
        shim = silverpalace_direct.stage_shim(self.prefix(), data_dir)
        name, key_arg, sealed = silverpalace_direct.build_handoff(
            constants=constants,
            install_dir=silverpalace.windows_path(self.prefix(), folder),
            device=silverpalace_direct.device_id(data_dir, self.prefix()),
            mac=silverpalace_direct.adapter_address(data_dir),
        )
        silverpalace_launcher.write_binding(self.prefix(), folder)
        extra = [
            *self._extra_args("launch_args"),
            *self.skip_intro_args(),
            *self.launch_extra_args(),
        ]
        self.info(f"{self.display_name}: starting the game directly, without the launcher")
        return silverpalace_direct.shim_argv(
            prefix=self.prefix(),
            install_dir=folder,
            shim=shim,
            name=name,
            key_arg=key_arg,
            sealed=sealed,
            extra=extra,
        )

    def _api_argv(self, argv: list[str], chosen: tuple[str, ...]) -> list[str]:
        """Only the handoff helper needs the switch after its own arguments."""
        if self._uses_profile_program():
            return super()._api_argv(argv, chosen)
        if getattr(self, "_direct_mode", "launcher") != "direct":
            return argv  # the publisher's launcher starts the game; it takes no game switch
        known = graphicsapi.known_flags(self.kind)
        return [
            *(arg for index, arg in enumerate(argv) if index < 6 or str(arg).lower() not in known),
            *chosen,
        ]

    def _prepare_folder(self) -> Path:
        """Record the installed version, keep the launcher's version file in step, warn."""
        version = self._adopt_launcher_version() or (self._read_version_file() or {}).get("version")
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
        return folder

    def _apply_engine_rhi(self) -> None:
        """Write the Graphics API choice to the game's Engine.ini before Play (#2440).

        The publisher's launcher starts the game without an API switch; the game reads this
        value on every start, from either path. A file of an unexpected shape is left alone
        and said so; nothing here may fail a Play.
        """
        try:
            self._apply_engine_rhi_unguarded()
        except Exception as exc:  # noqa: BLE001 - a game config must never block Play
            log.warning("%s: Engine.ini graphics API step failed: %s", self.display_name, exc)

    def _apply_engine_rhi_unguarded(self) -> None:
        known = graphicsapi.known_flags(self.kind)
        if any(str(arg).lower() in known for arg in self._extra_args("launch_args")):
            return  # the player chose the API in Launch arguments
        saved = profile_setting(self.ctx.profile, graphics_api.KEY, None)
        wanted = silverpalace_rhi.CHOICE_VALUES.get(str(saved))
        if graphicsapi.flags(self.kind, saved) is None:
            wanted = None
        key = silverpalace_rhi.RESTORE_KEY
        record = profile_setting(self.ctx.profile, key, None)
        if wanted is None and not isinstance(record, dict):
            return
        folder = self.install_dir().resolve()
        if not (
            isinstance(record, dict)
            and record.get("folder") == str(folder)
            and record.get("before") in silverpalace_rhi.VALUES
            and record.get("wrote") in silverpalace_rhi.CHOICE_VALUES.values()
        ):
            record = None
        if wanted is None and record is None:
            return
        if self._game_running() or self._running_elsewhere():
            self._engine_rhi_skipped("the game is running")
            return
        if wanted is None:
            out = silverpalace_rhi.set_rhi(folder, record["before"], expected=record["wrote"])
        else:
            out = silverpalace_rhi.set_rhi(folder, wanted)
        if out.status == "skipped":
            self._engine_rhi_skipped(out.reason)
            return  # keep the record so Automatic can retry
        self._engine_rhi_notice = ""
        if wanted is None:
            self.ctx.set(key, None)
            if out.status == "changed":
                self.info(f"{self.display_name}: restored the game's Graphics API in Engine.ini")
            return
        # Keep the original only across our own uninterrupted sequence of changes.
        ours = record is not None and record["wrote"] == out.found
        if out.status == "changed":
            first = record["before"] if ours else out.found
            self.ctx.set(key, {"folder": str(folder), "before": first, "wrote": wanted})
            self.info(
                f"{self.display_name}: Graphics API set in the game's Engine.ini, so it also "
                "applies when the publisher's launcher starts the game"
            )
        elif record is not None and not ours:
            self.ctx.set(key, None)

    def _engine_rhi_skipped(self, reason: str) -> None:
        # A failed direct start can build a second command for the same Play.
        if getattr(self, "_engine_rhi_notice", None) != reason:
            self._engine_rhi_notice = reason
            self.info(f"{self.display_name}: left the game's Engine.ini alone ({reason})")

    def _direct_argv(self, target: Path) -> list[str]:
        self._apply_engine_rhi()
        if self._uses_profile_program():
            # The user's own choice of program: the Graphics API switch still applies.
            return super()._direct_argv(target)
        if getattr(self, "_direct_mode", "launcher") != "direct":
            return self._launcher_argv()
        try:
            return graphics_api.apply_choice(self, self._handoff_argv(target))
        except (silverpalace_direct.HandoffError, OSError) as exc:
            self.info(
                f"{self.display_name}: the direct start is unavailable ({exc}); "
                "opening the publisher's launcher"
            )
            self._direct_mode = "launcher"
            return self._launcher_argv()

    def _launcher_argv(self) -> list[str]:
        folder = self._prepare_folder()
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
