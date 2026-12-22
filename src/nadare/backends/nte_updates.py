# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Who updates Neverness to Everness: Nadare (default) or Perfect World's launcher (#2580).

Play already opens the publisher's launcher, and its Update button patches the game in place.
With ``nte_updates: launcher`` Nadare leaves updates to it: no update of its own is offered
(so Play is never blocked and no automatic update starts), Update says to use the launcher, and
the version the launcher installed is recorded from its patcher config once it has closed.

In either mode, when Nadare updated the files past the launcher's record, the record is moved
aside before the launcher opens: the launcher then checks every file against its own list
instead of patching files that already changed. A game the launcher installed itself may sit in
its own folder (``fhd``); Nadare finds it there.
"""

from __future__ import annotations

import json
import logging
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ..core import atomicfile, nte_launcher
from ..core.backends import BackendError, Option, Status
from ..core.sources import nte
from .launcher_guard import LauncherVersionGuard
from .nte_voices import FULL_GAME_KEY
from .wine import profile_setting

log = logging.getLogger(__name__)

OPTION_KEY = "nte_updates"
NADARE = "nadare"
LAUNCHER = "launcher"
#: Where the launcher records the version it installed (``<ResVersion>``).
PATCHER_CONFIG = Path("NTEGlobal/UserData/Patcher/PatcherSDK/config.xml")
#: A launcher that installs the game from nothing (1.0.8 on) keeps it in this folder of the
#: install folder, and its record under ``Patcher/fhd``. One that took over an older install
#: keeps both where they were.
FHD_DIR = "fhd"
FHD_PATCHER_CONFIG = Path("NTEGlobal/UserData/Patcher/fhd/PatcherSDK/config.xml")
#: Repair and Check game files when the launcher keeps the game in its own folder.
OWN_FOLDER_REPAIR = (
    "Perfect World's launcher keeps these game files: press Play, then the launcher's "
    "Repair Files"
)
#: Keys that offer an update in a status; launcher mode clears them all.
_UPDATE_KEYS = ("pending_game_files", "pending_voice_packs")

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


def uses_fhd_layout(install_dir: Path) -> bool:
    """True when the launcher installed the game in its own folder, ``fhd``."""
    if (install_dir / nte.EXE).is_file() or (install_dir / PATCHER_CONFIG).is_file():
        return False
    return (install_dir / FHD_DIR / nte.EXE).is_file() or (
        install_dir / FHD_PATCHER_CONFIG
    ).is_file()


def patcher_config(install_dir: Path) -> Path:
    """The launcher's record for the layout in ``install_dir``."""
    return install_dir / (FHD_PATCHER_CONFIG if uses_fhd_layout(install_dir) else PATCHER_CONFIG)


def launcher_version(install_dir: Path) -> str | None:
    """The ``ResVersion`` the launcher recorded, or ``None`` when absent or unreadable."""
    try:
        root = ET.fromstring(patcher_config(install_dir).read_bytes())
    except (OSError, ET.ParseError):
        return None
    node = root.find("ResVersion")
    text = (node.text or "").strip() if node is not None else ""
    return text if version_key(text) is not None else None


class NteUpdatesMixin(LauncherVersionGuard):
    """Mixin for the NTE backend: launcher mode, and following the launcher's updates."""

    def _updates_by_launcher(self) -> bool:
        saved = profile_setting(self.ctx.profile, OPTION_KEY, NADARE)  # type: ignore[attr-defined]
        return str(saved or "").strip().lower() == LAUNCHER

    def _game_program_present(self) -> bool:
        target = self.direct_target()  # type: ignore[attr-defined]
        return target is not None and target.is_file()

    def _launcher_version_ahead(self) -> str | None:
        # Nadare mode keeps its own record: an update the launcher made is fetched again.
        if not self._updates_by_launcher() or self._install_incomplete():  # type: ignore[attr-defined]
            return None
        found = launcher_version(self.install_dir())  # type: ignore[attr-defined]
        if found is None:
            return None
        record = self._read_version_file()  # type: ignore[attr-defined]
        if record is None:
            # The launcher installed the game: its record is written once the download and
            # its check have finished.
            return found if self._game_program_present() else None
        have = version_key(record.get("version"))
        if have is None or version_key(found) <= have:  # type: ignore[operator]
            return None
        return found

    def _adopted_record_extra(self) -> dict[str, object]:
        # The launcher fetches every file of its version: nothing is missing from 1.6 on.
        return {FULL_GAME_KEY: True}

    def _retire_stale_launcher_record(self) -> Path | None:
        """Move the launcher's record aside when Nadare updated the files past it.

        The launcher would patch from the version it recorded, over files that already
        changed. Without a record it checks every file against its own list and fetches only
        what differs, then writes a new record. The old one is kept beside it, renamed.
        """
        record = self._read_version_file()  # type: ignore[attr-defined]
        have = version_key((record or {}).get("version"))
        found = launcher_version(self.install_dir())  # type: ignore[attr-defined]
        if have is None or found is None or version_key(found) >= have:  # type: ignore[operator]
            return None
        path = patcher_config(self.install_dir())  # type: ignore[attr-defined]
        moved = path.with_name(f"{path.name}.nadare-{found}-{int(time.time())}")
        try:
            path.rename(moved)
        except OSError as exc:
            log.warning("NTE: could not move the launcher's record aside: %s", exc)
            return None
        self.info(  # type: ignore[attr-defined]
            f"NTE: Nadare installed {record['version']} but the launcher recorded {found}; its "  # type: ignore[index]
            f"record is now {moved.name}, so the launcher checks every file"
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
        if target == root / nte.EXE and uses_fhd_layout(root):
            return root / FHD_DIR / nte.EXE
        return target

    def repair(self) -> None:
        if uses_fhd_layout(self.install_dir()):  # type: ignore[attr-defined]
            raise BackendError(OWN_FOLDER_REPAIR)
        super().repair()  # type: ignore[misc]

    def verify(self, quick: bool = False) -> dict[str, Any]:
        # Nadare's check would look for the game in the install folder itself.
        if uses_fhd_layout(self.install_dir()):  # type: ignore[attr-defined]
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

    def update(self) -> None:
        if self._updates_by_launcher():
            raise BackendError(
                f"{self.display_name} updates in Perfect World's launcher (Settings: Updates): "  # type: ignore[attr-defined]
                "press Play, then the launcher's Update"
            )
        super().update()  # type: ignore[misc]

    def launch(self) -> int:
        try:
            return super().launch()  # type: ignore[misc]
        finally:
            # The launcher may have updated the game while it was open.
            self._adopt_after_launcher_exit()

    def _direct_status_parts(
        self, target: Path | None, incomplete: bool
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        launcher = self._updates_by_launcher()
        if launcher:
            self._adopt_after_launcher_exit()
        additions, version, early = super()._direct_status_parts(target, incomplete)  # type: ignore[misc]
        if uses_fhd_layout(self.install_dir()):  # type: ignore[attr-defined]
            additions.update(can_repair=False, can_quick_check=False)
        if launcher:
            additions["updates_by_launcher"] = True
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
    "patcher_config",
    "uses_fhd_layout",
]
