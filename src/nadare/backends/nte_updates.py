# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Who updates Neverness to Everness: Nadare (default) or Perfect World's launcher (#2580).

Play already opens the publisher's launcher, and its Update button patches the game in place.
With ``nte_updates: launcher`` Nadare leaves updates to it: no update of its own is offered
(so Play is never blocked and no automatic update starts), Update says to use the launcher, and
the version the launcher installed is recorded from its patcher config once it has closed.

The launcher trusts its records: with a file list of an older version it deletes every game file
that differs from that list. So Nadare moves all of the launcher's records aside before it changes
a game file, and again before the launcher opens when they are older than the files. Without any
record the launcher checks each file by its content and keeps the ones that are right.

A game the launcher installed itself may sit in its own folder (``fhd``); Nadare finds it there.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import stat
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import atomicfile, directdl, diskspace, nte_launcher
from ..core.backends import REMOVE_OLD_FIRST, BackendError, Option, Status
from ..core.events import Event
from ..core.sources import nte
from .launcher_guard import LauncherVersionGuard
from .nte_edition import CATEGORIES, managed_hd
from .nte_voices import FULL_GAME_KEY
from .wine import profile_setting

log = logging.getLogger(__name__)

OPTION_KEY = "nte_updates"
NADARE = "nadare"
LAUNCHER = "launcher"
#: Where the launcher records the version it installed (``<ResVersion>``).
PATCHER_CONFIG = Path("NTEGlobal/UserData/Patcher/PatcherSDK/config.xml")
#: The launcher's list of the files it installed, beside its version record.
PATCHER_FILE_LIST = PATCHER_CONFIG.with_name("ResList.xml")
#: A launcher that installs the game from nothing (1.0.8 on) keeps each edition in a folder of
#: its own, UHD in ``fhd`` and HD in ``hd``, with its record under ``Patcher/<folder>``. One
#: that took over an older install keeps both where they were.
EDITION_DIRS = ("fhd", "hd")
#: The launcher's settings; ``Category`` in ``[MulClient]`` is the edition picked in its window.
LAUNCHER_SETTINGS = Path("NTEGlobal/UserData/Config/Config.ini")
#: Repair and Check game files when the launcher keeps the game in its own folder.
OWN_FOLDER_REPAIR = (
    "Perfect World's launcher keeps these game files: press Play, then the launcher's Repair Files"
)
#: How long to wait for the file system to give back the space of deleted files.
SPACE_BACK_SECONDS = 60.0
#: Keys that offer an update in a status; launcher mode clears them all.
_UPDATE_KEYS = ("pending_game_files", "pending_voice_packs", "pending_quality")

OPTION = Option(
    OPTION_KEY,
    "Updates",
    "choice",
    "Who downloads new versions. Nadare: the Update button, with the voice language set here. "
    "Perfect World's launcher: press Play, then the launcher's own Update; Nadare offers no "
    "update and records the version the launcher installed.",
    default=NADARE,
    choices=(("Nadare", NADARE), ("Perfect World's launcher", LAUNCHER)),
)


def version_key(value: object) -> tuple[int, ...] | None:
    """``"1.6.2"`` as ``(1, 6, 2)``; ``None`` for anything that is not dotted numbers."""
    parts = str(value or "").strip().split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _edition_config(folder: str) -> Path:
    return Path("NTEGlobal/UserData/Patcher") / folder / "PatcherSDK/config.xml"


def _picked_edition(install_dir: Path) -> str | None:
    """The edition picked in the launcher's window, or ``None`` when its settings do not say."""
    try:
        with (install_dir / LAUNCHER_SETTINGS).open("rb") as handle:
            text = handle.read(1 << 20).decode("utf-8-sig", "replace")
    except OSError:
        return None
    section = ""
    for line in map(str.strip, text.splitlines()):
        if line.startswith("["):
            section = line
        elif section == "[MulClient]" and line.partition("=")[0].strip() == "Category":
            return line.partition("=")[2].strip()
    return None


def own_folder(install_dir: Path) -> str | None:
    """The launcher's own folder that holds the game (``fhd`` or ``hd``), or ``None``.

    The game program decides, not a record: a record can outlive the files it was about.
    """
    if (install_dir / nte.EXE).is_file():
        return None
    found = [name for name in EDITION_DIRS if (install_dir / name / nte.EXE).is_file()]
    if "hd" in found and managed_hd(install_dir):
        # Nadare's own HD download (#2829), unless the player moved to the launcher's UHD.
        return "fhd" if "fhd" in found and _picked_edition(install_dir) == "fhd" else None
    if len(found) > 1:
        picked = _picked_edition(install_dir)
        return picked if picked in found else found[0]
    return found[0] if found else None


def damaged_folder(install_dir: Path) -> Path | None:
    """The launcher's own UHD folder when it holds game files but not the game program (#2863).

    ``None`` when the older folder has files too: Install completes those. HD needs no check:
    Nadare's own HD download goes into the launcher's folder.
    """
    folder = install_dir / EDITION_DIRS[0]
    if (folder / nte.EXE).is_file() or _has_files(install_dir / "Client"):
        return None
    return folder if _has_files(folder / "Client") else None


def _has_files(folder: Path) -> bool:
    try:
        return next(folder.iterdir(), None) is not None
    except OSError:
        return False


def launcher_root(folder: Path) -> Path | None:
    """The launcher's folder when ``folder`` is an edition folder in it, else ``None``."""
    if folder.name in EDITION_DIRS and (folder.parent / "NTEGlobal").is_dir():
        return folder.parent
    return None


def forget_missing_install(install_dir: Path) -> None:
    """Let the launcher look again for a game at the top of ``install_dir`` (#2580).

    Opened while those files were gone, it notes ``previousGameExist=0`` and from then on looks
    only in ``fhd``: a game that is complete again is offered as a new download. Without the
    line it looks for itself. A copy it made in ``fhd`` stays its choice.
    """
    if not (install_dir / nte.EXE).is_file() or (install_dir / "fhd" / nte.EXE).is_file():
        return
    path = install_dir / LAUNCHER_SETTINGS
    try:
        data = atomicfile.read_regular_bytes(path, max_bytes=1 << 20)
        section, kept = b"", []
        for line in data.splitlines(keepends=True):
            text = line.strip().removeprefix(b"\xef\xbb\xbf")
            if text.startswith(b"["):
                section = text
            key, _, value = text.partition(b"=")
            if section == b"[GENERAL]" and key.strip() == b"previousGameExist":
                if value.strip() == b"0":
                    continue
            kept.append(line)
        if b"".join(kept) != data:
            atomicfile.write(path, b"".join(kept))
            log.info("NTE: the launcher will look for the repaired game again")
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("NTE: could not correct the launcher's settings: %s", exc)


def patcher_config(install_dir: Path) -> Path:
    """The launcher's record for the layout in ``install_dir``."""
    folder = own_folder(install_dir)
    return install_dir / (_edition_config(folder) if folder else PATCHER_CONFIG)


def launcher_version(install_dir: Path, config: Path | None = None) -> str | None:
    """The ``ResVersion`` the launcher recorded, or ``None`` when absent or unreadable."""
    try:
        path = config or patcher_config(install_dir)
        root = ET.fromstring(atomicfile.read_regular_bytes(path, max_bytes=1024 * 1024))
    except (OSError, ET.ParseError):
        return None
    node = root.find("ResVersion")
    text = (node.text or "").strip() if node is not None else ""
    return text if version_key(text) is not None else None


class NteUpdatesMixin(LauncherVersionGuard):
    """Mixin for the NTE backend: launcher mode, and following the launcher's updates."""

    def _own_folder(self) -> str | None:
        return own_folder(self.install_dir())  # type: ignore[attr-defined]

    def _launcher_config(self) -> Path:
        """The launcher's record of the edition this call is about."""
        root = self.install_dir()  # type: ignore[attr-defined]
        if own_folder(root) is None and self._edition() == nte.HD:  # type: ignore[attr-defined]
            return root / _edition_config(CATEGORIES[nte.HD])  # type: ignore[no-any-return]
        return patcher_config(root)

    def _install_incomplete(self) -> bool:
        # The marker is about Nadare's download into the older folder, not the launcher's own.
        return self._own_folder() is None and super()._install_incomplete()  # type: ignore[misc]

    def _updates_by_launcher(self) -> bool:
        # Nadare's update would download a second copy beside the launcher's own folder.
        if self._own_folder() is not None:
            return True
        saved = profile_setting(self.ctx.profile, OPTION_KEY, NADARE)  # type: ignore[attr-defined]
        return str(saved or "").strip().lower() == LAUNCHER

    def _game_program_present(self) -> bool:
        target = self.direct_target()  # type: ignore[attr-defined]
        return target is not None and target.is_file()

    def _launcher_version_ahead(self) -> str | None:
        # Nadare mode keeps its own record: an update the launcher made is fetched again.
        if not self._updates_by_launcher() or self._install_incomplete():
            return None
        found = launcher_version(self.install_dir(), self._launcher_config())  # type: ignore[attr-defined]
        if found is None:
            return None
        record = self._read_version_file()  # type: ignore[attr-defined]
        if record is None:
            # The launcher installed the game: its record is written once the download and
            # its check have finished.
            return found if self._game_program_present() else None
        if self._own_folder() is not None:
            # A newer version Nadare recorded was about the older folder.
            return found if found != record.get("version") else None
        have = version_key(record.get("version"))
        if have is None or version_key(found) <= have:  # type: ignore[operator]
            return None
        return found

    def _adopted_record_extra(self) -> dict[str, object]:
        # The launcher fetches every file of its version: nothing is missing from 1.6 on.
        return {FULL_GAME_KEY: True}

    def _refuse_if_no_space(self) -> None:
        if self._read_version_file() is None:  # type: ignore[attr-defined]
            super()._refuse_if_no_space()  # type: ignore[misc]
        # Else _make_room decides, with the real file list and a way out.

    @contextmanager
    def removing_old_files(self) -> Iterator[None]:
        self._may_remove_old = True
        try:
            yield
        finally:
            self._may_remove_old = False

    def _prepare_sync(self, plan: Any, workers: int, chunk_cache: Path | None = None) -> Any:
        # An edition folder set as the game folder: its records are in the folder above.
        root = launcher_root(self.install_dir())  # type: ignore[attr-defined]
        if root is not None:
            raise BackendError(
                f"Perfect World's launcher keeps these game files. Set the game folder to {root}, "
                "then press Play and use the launcher's own Update or Repair Files"
            )
        old: list[Path] = []
        need = 0
        if self._read_version_file() is not None:  # type: ignore[attr-defined]
            old, need = self._make_room(plan, chunk_cache)
        prepared = super()._prepare_sync(plan, workers, chunk_cache)  # type: ignore[misc]
        if not old:
            return prepared
        # The unfinished-install marker is on disk now. Not "was complete" any more: a download
        # that stops before its first file must leave RESUME, not a game without its files.
        was_marked, _was_complete, trust, update = prepared
        self._remove_old_files(old, need)
        return was_marked, False, trust, update

    def _make_room(self, plan: Any, chunk_cache: Path | None) -> tuple[list[Path], int]:
        """Old files to delete before the download, and the space it then needs.

        Nothing to delete when both versions fit. Raises, with the installed version still
        untouched, when they do not and the player has not agreed or deleting would not help.
        The sync asks again, but only after the launcher's records were moved aside.
        """
        root = self.install_dir()  # type: ignore[attr-defined]
        try:
            files, _packs = directdl.plan_missing(
                plan, root, verify=False, cancel=self.ctx.cancel  # type: ignore[attr-defined]
            )
            need = directdl._loose_space_needed(files, root, chunk_cache, workers=1)
        except directdl.DirectError as exc:
            raise BackendError(f"{self.display_name}: {exc}") from exc  # type: ignore[attr-defined]
        try:
            diskspace.check_space(root, need)
            return [], need
        except BackendError as exc:
            refused = exc
        free = diskspace.free_bytes(root)
        if not getattr(self, "_repairing", False):
            old, freed = self._old_files(plan, files, root)
            # Against a folder without the old files: every listed file is then written whole.
            alone = directdl._loose_space_needed(files, root / ".none", chunk_cache, workers=1)
            if old and free + freed >= diskspace.free_needed(alone):
                if getattr(self, "_may_remove_old", False):
                    return old, alone
                raise BackendError(
                    f"{refused.message}. The old and new files are both there during the update. "
                    f"Free up space, or {REMOVE_OLD_FIRST}. Nothing was changed",
                    code=refused.code,
                )
        size = directdl.plan_size(plan)
        whole = diskspace.free_needed(max(size.install, size.download))
        help_text = "Free up space"
        if free + diskspace.tree_bytes(root) >= whole:
            help_text += (
                ", or uninstall the game and install it again: that needs "
                f"{diskspace.human_size(whole)} in all, and you may have to sign in again"
            )
        raise BackendError(
            f"{refused.message}. The old and new files are both there during the update. "
            f"{help_text}. Nothing was changed",
            code=refused.code,
        )

    def _old_files(self, plan: Any, files: Any, root: Path) -> tuple[list[Path], int]:
        """The installed files ``plan`` replaces or drops, and the disk space they give back.

        Only names in the new list or in Nadare's own record of the old version: the launcher,
        its sign-in and anything the player put there are in neither.
        """
        names = {directdl.safe_relative_path(rf.path): None for rf in files}
        try:
            dropped = directdl._dropped_loose_files(plan, root)
            directdl._refuse_list_without_game(plan, dropped)
        except directdl.DirectError as exc:
            raise BackendError(f"{self.display_name}: {exc}") from exc  # type: ignore[attr-defined]
        names.update({name: entry["size"] for name, entry in dropped.items()})
        old: list[Path] = []
        freed = 0
        for name, size in names.items():
            if name.split("/", 1)[0].lower() == "nteglobal":
                continue
            try:
                path = directdl._safe_destination_path(root, name, directory=False)
                info = path.lstat()
            except (OSError, directdl.DirectError):
                continue
            if not stat.S_ISREG(info.st_mode) or (size is not None and info.st_size != size):
                continue
            if info.st_nlink > 1:
                continue  # another name keeps the data: deleting this one frees nothing
            old.append(path)
            freed += info.st_blocks * 512
        return old, freed

    def _remove_old_files(self, old: list[Path], need: int) -> None:
        root = self.install_dir()  # type: ignore[attr-defined]
        self.ctx.emit(  # type: ignore[attr-defined]
            Event("step", f"{self.display_name}: removing the old game files to make room")  # type: ignore[attr-defined]
        )
        for path in old:
            self.ctx.cancel.raise_if_cancelled()  # type: ignore[attr-defined]
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                raise BackendError(
                    f"cannot remove {path}: {exc.strerror or exc}. Press RESUME to go on"
                ) from exc
        self.info(f"NTE: removed {len(old)} old game file(s) before the download")  # type: ignore[attr-defined]
        # Btrfs gives the space back a little after the delete.
        os.sync()
        deadline = time.monotonic() + SPACE_BACK_SECONDS
        while (
            diskspace.free_bytes(root) < diskspace.free_needed(need)
            and time.monotonic() < deadline
        ):
            self.ctx.cancel.raise_if_cancelled()  # type: ignore[attr-defined]
            time.sleep(0.5)

    def _write_install_marker(self, update: tuple[str, str] | None = None) -> None:
        # Every install, update and repair passes here, after its last refusal and before the
        # first changed file: a cancelled one must not leave records of files it replaced. Before
        # the marker, so an install whose records cannot be moved is not called incomplete.
        self._move_launcher_records("before Nadare changes the game files")
        super()._write_install_marker(update)  # type: ignore[misc]

    def _retire_stale_launcher_record(self) -> Path | None:
        """Move the launcher's records aside when they are not about the files that are there.

        They are older than Nadare's update, or a file list without a readable version record
        (0.1.0b43 moved only the latter).
        """
        root = self.install_dir()  # type: ignore[attr-defined]
        if own_folder(root) is not None:
            return None  # only the launcher writes there
        moved = None
        for edition in nte.EDITIONS:  # the player can pick either one in the launcher
            with self._about(edition):  # type: ignore[attr-defined]
                moved = self._retire_edition_record() or moved
        return moved

    def _retire_edition_record(self) -> Path | None:
        config = self._launcher_config()
        if self._edition() == nte.HD and not managed_hd(self.install_dir()):  # type: ignore[attr-defined]
            return None  # the launcher's own hd folder
        found = launcher_version(self.install_dir(), config)  # type: ignore[attr-defined]
        if found is None:
            if not config.with_name(PATCHER_FILE_LIST.name).exists():
                return None
            return self._move_launcher_records("its file list has no version")
        record = self._read_version_file()  # type: ignore[attr-defined]
        have = version_key((record or {}).get("version"))
        if have is None or version_key(found) >= have:  # type: ignore[operator]
            return None
        return self._move_launcher_records(
            f"Nadare installed {record['version']}, the launcher recorded {found}"  # type: ignore[index]
        )

    def _move_launcher_records(self, why: str) -> Path | None:
        """Rename the folder with all of the launcher's records; ``None`` when there is none.

        Raises when it cannot be moved: going on would let the launcher delete game files.
        """
        folder = self._launcher_config().parent
        if not folder.exists():
            return None
        stem = f"{folder.name}.nadare-{int(time.time())}"
        moved = folder.with_name(stem)
        number = 1
        while moved.exists():
            number += 1
            moved = folder.with_name(f"{stem}-{number}")
        try:
            folder.rename(moved)
        except OSError as exc:
            raise BackendError(
                f"cannot move the NTE launcher's old records aside ({exc.strerror or exc}): with "
                f"them the launcher would delete game files. Check that {folder.parent} is "
                "writable, then try again"
            ) from exc
        self.info(  # type: ignore[attr-defined]
            f"NTE: moved the launcher's records to {moved.name} ({why}); the launcher checks "
            "every file when it next opens"
        )
        return moved

    def _ensure_nte_launcher(self) -> Path:
        try:
            return nte_launcher.ensure_launcher(
                self.install_dir(),  # type: ignore[attr-defined]
                data_dir=self._data_dir(),  # type: ignore[attr-defined]
                emit=self.ctx.emit,  # type: ignore[attr-defined]
                cancel=self.ctx.cancel,  # type: ignore[attr-defined]
            )
        except nte_launcher.NteLauncherError as exc:
            raise BackendError(f"cannot prepare the NTE launcher: {exc}") from exc

    def direct_target(self) -> Path | None:
        target: Path | None = super().direct_target()  # type: ignore[misc]
        root = self.install_dir()  # type: ignore[attr-defined]
        folder = own_folder(root)
        if target == root / nte.EXE and folder is not None:
            return root / folder / nte.EXE  # type: ignore[no-any-return]
        return target

    def repair(self) -> None:
        if self._own_folder() is not None:
            raise BackendError(OWN_FOLDER_REPAIR)
        super().repair()  # type: ignore[misc]

    def verify(self, quick: bool = False) -> dict[str, Any]:
        # Nadare's check would look for the game in the install folder itself.
        if self._own_folder() is not None:
            raise BackendError(OWN_FOLDER_REPAIR)
        return super().verify(quick)  # type: ignore[misc,no-any-return]

    def _move_latest_forward(self, version: str) -> None:
        """The launcher installed a newer version than the last check found: say so, keeping
        the check time, so the page does not show the installed version as behind."""
        latest = self._read_latest()  # type: ignore[attr-defined]
        published = version_key(latest["version"]) if latest else None
        wanted = version_key(version)
        if latest is None or published is None or wanted is None or published >= wanted:
            return
        atomicfile.write(
            self._latest_path(),  # type: ignore[attr-defined]
            json.dumps({**latest, "version": version}),
            make_parent=True,
        )

    def install(self) -> None:
        if self._own_folder() is not None:
            raise BackendError(OWN_FOLDER_REPAIR)
        damaged = self._damaged_launcher_copy()
        if damaged:
            raise BackendError(damaged)
        super().install()  # type: ignore[misc]

    def update(self) -> None:
        if self._own_folder() is not None:
            raise BackendError(
                f"Perfect World's launcher installed {self.display_name} in its own folder and "  # type: ignore[attr-defined]
                "updates it there: press Play, then the launcher's Update"
            )
        if self._updates_by_launcher():
            raise BackendError(
                f"{self.display_name} updates in Perfect World's launcher (Settings: Updates): "  # type: ignore[attr-defined]
                "press Play, then the launcher's Update"
            )
        target = self.direct_target()  # type: ignore[attr-defined]
        if (
            target is not None
            and not target.is_file()
            and self._interrupted_update() is not None  # type: ignore[attr-defined]
        ):
            self.install()  # type: ignore[attr-defined]  # the old exe went first: like RESUME
            return
        super().update()  # type: ignore[misc]

    def _refresh_predownload_state(self) -> None:
        # The launcher fetches the next version ahead itself (#2856).
        if not self._updates_by_launcher():
            super()._refresh_predownload_state()  # type: ignore[misc]

    def predownload(self) -> dict[str, Any]:
        if self._updates_by_launcher():
            raise BackendError(
                "Perfect World's launcher updates this install: press Play and download the "
                "next version ahead in the launcher"
            )
        return super().predownload()  # type: ignore[misc,no-any-return]

    def launch(self) -> int:
        try:
            return super().launch()  # type: ignore[misc]
        finally:
            # The launcher may have updated the game while it was open.
            self._adopt_after_launcher_exit()

    def _damaged_launcher_copy(self) -> str:
        """Why Install would make a second copy beside the launcher's damaged one, or ``""``."""
        damaged = damaged_folder(self.install_dir())  # type: ignore[attr-defined]
        if damaged is None or self._chosen_edition() != nte.UHD:  # type: ignore[attr-defined]
            return ""
        return (
            f"{damaged} holds an unfinished or damaged copy that Perfect World's launcher "
            f"made: {Path(nte.EXE).name} is missing. Nadare would download a second copy "
            "beside it. Move or delete that folder, then press Install"
        )

    def _missing_files(self) -> tuple[str, int]:
        """What the page says of a game that lost files, and the bytes Install can keep."""
        damaged = self._damaged_launcher_copy()
        if damaged:
            return damaged, 0
        client = self._edition_root() / nte.EXE.partition("/")[0]  # type: ignore[attr-defined]
        kept = diskspace.tree_bytes(client) if _has_files(client) else 0
        if not kept:
            return "", 0
        return (
            f"Some game files are missing; {diskspace.human_size(kept)} is still here. "
            "Press INSTALL: it keeps what is good and downloads only the rest"
        ), kept

    def kept_install_bytes(self) -> int:
        """What Install can keep of the chosen edition; the install window's figure (#2829)."""
        return self._missing_files()[1]

    def _direct_status_parts(
        self, target: Path | None, incomplete: bool
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        launcher = self._updates_by_launcher()
        if launcher:
            self._adopt_after_launcher_exit()
        additions, version, early = super()._direct_status_parts(target, incomplete)  # type: ignore[misc]
        if early is not None and not incomplete:
            message, kept = self._missing_files()
            if message:
                early = dataclasses.replace(early, message=message)
            if kept:
                additions["kept_bytes"] = kept  # the install sheet asks for the rest only
        if self._own_folder() is not None:
            additions.update(can_repair=False, can_quick_check=False)
        if launcher:
            additions["updates_by_launcher"] = True
            additions.pop("predownload_version", None)
            additions.pop("predownload_ready", None)
            if additions.get("update_available"):
                additions["update_available"] = False
                for key in _UPDATE_KEYS:
                    additions.pop(key, None)
                # The missing-files and voice-pack labels name what Nadare would fetch.
                latest = self._read_latest()  # type: ignore[attr-defined]
                if latest:
                    additions["latest_version"] = str(latest["version"])
                else:
                    additions.pop("latest_version", None)
        return additions, version, early


__all__ = [
    "LAUNCHER",
    "NADARE",
    "OPTION",
    "OPTION_KEY",
    "NteUpdatesMixin",
    "launcher_version",
    "own_folder",
    "patcher_config",
]
