# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""NTE's UHD and HD editions (#2829).

They are two separate downloads that share almost no file, each with a version of its own. UHD
stays at the top of the game folder, where Nadare always put it; HD goes into ``hd/``, where the
publisher's launcher keeps it. ``hd/`` has its own version record and install marker, so a
stopped or failed switch never touches the edition that plays: until the chosen edition is
complete the game starts with the other one. The old one is only deleted when the player agrees.

Which edition a call is about: a download is about the chosen one, everything else about the
one that plays.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ..core import atomicfile, directdl, diskspace, installlock, removal
from ..core.backends import BackendError, Option, Status
from ..core.gameversion import INCOMPLETE_MARKER, VERSION_FILE, marker_present, read_version_record
from ..core.sources import nte
from .wine import profile_setting

log = logging.getLogger(__name__)

OPTION_KEY = "nte_edition"
DEFAULT = nte.UHD
#: What the launcher calls each edition in its settings.
CATEGORIES = {nte.UHD: "fhd", nte.HD: "hd"}

OPTION = Option(
    OPTION_KEY,
    "Game edition",
    "choice",
    "HD has smaller textures and is the smaller download. Switch between them in Nadare, not in "
    "the game's launcher (unless that launcher installed or updates the game). Switching later "
    "needs space for both until the new one is complete.",
    default=DEFAULT,
    choices=(("UHD", nte.UHD), ("HD", nte.HD)),
)


def edition_folder(install_dir: Path, edition: str) -> Path:
    """The folder that holds ``edition``'s ``Client``, version record and marker."""
    return install_dir / nte.EDITIONS[edition][0]


def managed_hd(install_dir: Path) -> bool:
    """Whether Nadare made (or is making) the ``hd`` folder; else it is the launcher's."""
    folder = edition_folder(install_dir, nte.HD)
    return read_version_record(folder) is not None or marker_present(folder / INCOMPLETE_MARKER)


def with_category(data: bytes, category: str) -> bytes:
    """The launcher's settings with ``category`` picked; every other byte stays as it was."""
    newline = b"\r\n" if b"\r\n" in data or not data else b"\n"
    wanted = b"Category=" + category.encode()
    lines = data.splitlines(keepends=True)
    section = b""
    header = None
    for index, line in enumerate(lines):
        text = line.strip().removeprefix(b"\xef\xbb\xbf")
        if text.startswith(b"["):
            section = text
            if text == b"[MulClient]" and header is None:
                header = index
        elif section == b"[MulClient]" and text.partition(b"=")[0].strip() == b"Category":
            lines[index] = wanted + (line[len(line.rstrip(b"\r\n")) :] or newline)
            return b"".join(lines)
    if header is None:
        if lines and not lines[-1].endswith((b"\n", b"\r")):
            lines[-1] += newline
        return b"".join(lines) + b"[MulClient]" + newline + wanted + newline
    if not lines[header].endswith((b"\n", b"\r")):
        lines[header] += newline
    lines.insert(header + 1, wanted + newline)
    return b"".join(lines)


class NteEditionMixin:
    """Mixin for the NTE backend, below :class:`~.nte_updates.NteUpdatesMixin`."""

    #: The edition a running download is about; ``None`` outside one.
    _edition_target: str | None = None

    # ---- which edition ----------------------------------------------------

    def _chosen_edition(self) -> str:
        saved = str(profile_setting(self.ctx.profile, OPTION_KEY, "") or "").strip().lower()  # type: ignore[attr-defined]
        return saved if saved in nte.EDITIONS else self._default_edition()

    #: Settings writes this choice even when it is the default: with nothing saved an install
    #: that has only HD stays HD, so picking UHD there must be on record.
    always_saved_options = (OPTION_KEY,)

    def option_default(self, option: Option) -> Any:
        if option.key == OPTION_KEY:
            return self._default_edition()
        return super().option_default(option)  # type: ignore[misc]

    def _default_edition(self) -> str:
        # A game added again without its settings: the edition that is there.
        root = self.install_dir()  # type: ignore[attr-defined]
        only_hd = managed_hd(root) and not (root / nte.EXE).is_file()
        return nte.HD if only_hd else DEFAULT

    def other_edition_folder(self) -> Path:
        """The game files of the edition the chosen one does not use."""
        root: Path = self.install_dir()  # type: ignore[attr-defined]
        return root / ("hd" if self._chosen_edition() == nte.UHD else nte.EXE.partition("/")[0])

    def _edition_complete(self, edition: str) -> bool:
        folder = edition_folder(self.install_dir(), edition)  # type: ignore[attr-defined]
        if not (folder / nte.EXE).is_file() or marker_present(folder / INCOMPLETE_MARKER):
            return False
        # Installs from before the version record existed are at the top of the game folder.
        return edition == nte.UHD or read_version_record(folder) is not None

    def _playing_edition(self) -> str:
        chosen = self._chosen_edition()
        if self._own_folder() is not None:  # type: ignore[attr-defined]
            return nte.UHD  # the launcher's own folder: its record is at the top
        if self._edition_complete(chosen):
            return chosen
        return next((e for e in nte.EDITIONS if self._edition_complete(e)), chosen)

    def _edition(self) -> str:
        return self._edition_target or self._playing_edition()

    def _pending_edition(self) -> str | None:
        """The chosen edition while the game still plays the other one."""
        if self._own_folder() is not None:  # type: ignore[attr-defined]
            return None
        chosen = self._chosen_edition()
        return chosen if chosen != self._playing_edition() else None

    @contextlib.contextmanager
    def _about(self, edition: str) -> Iterator[None]:
        before, self._edition_target = self._edition_target, edition
        try:
            yield
        finally:
            self._edition_target = before

    # ---- each edition's own records ---------------------------------------

    def _edition_root(self) -> Path:
        return edition_folder(self.install_dir(), self._edition())  # type: ignore[attr-defined]

    def _install_marker_path(self) -> Path:
        return self._edition_root() / INCOMPLETE_MARKER

    def _version_path(self) -> Path:
        return self._edition_root() / VERSION_FILE

    def _read_version_file(self) -> dict[str, Any] | None:
        if self._edition() == nte.UHD:
            return super()._read_version_file()  # type: ignore[misc,no-any-return]
        record = read_version_record(self._edition_root())
        version = record.get("version") if record is not None else None
        return record if isinstance(version, str) and version else None

    def _latest_variant(self) -> str:
        return "" if self._edition() == nte.UHD else self._edition()

    def _installed_tag(self) -> str:
        return nte.EDITIONS[self._edition()][2]

    def _predownload_state_path(self) -> Path:
        path: Path = super()._predownload_state_path()  # type: ignore[misc]
        return path if self._edition() == nte.UHD else path.with_name("predownload-hd.json")

    def _predownload_cache_root(self) -> Path:
        path: Path = super()._predownload_cache_root()  # type: ignore[misc]
        return path if self._edition() == nte.UHD else path.with_name("predownload-hd")

    def direct_target(self) -> Path | None:
        target: Path | None = super().direct_target()  # type: ignore[misc]
        if target == self.install_dir() / nte.EXE:  # type: ignore[attr-defined]
            return self._edition_root() / nte.EXE
        return target

    # ---- downloads --------------------------------------------------------

    def plan_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = super().plan_kwargs()  # type: ignore[misc]
        edition = self._edition()
        return kwargs if edition == nte.UHD else {**kwargs, "edition": edition}

    def _refresh_published_version(self) -> None:
        with self._about(self._pending_edition() or self._playing_edition()):
            super()._refresh_published_version()  # type: ignore[misc]

    def _sync_direct(self) -> dict[str, Any]:
        repairing = getattr(self, "_repairing", False)
        edition = self._playing_edition() if repairing else self._chosen_edition()
        with self._about(edition):
            return super()._sync_direct()  # type: ignore[misc,no-any-return]

    def _before_sync(self) -> None:
        folder = self._edition_root()
        # Each part below the game folder: the download must not leave it through a link.
        for path in (folder, folder / nte.EXE.partition("/")[0]):
            if path != self.install_dir() and path.is_symlink():  # type: ignore[attr-defined]
                raise BackendError(
                    f"{path} is a link. Nadare keeps this edition inside the game folder: "
                    "remove the link, then try again"
                )
        super()._before_sync()  # type: ignore[misc]

    def _prepare_sync(self, plan: Any, *args: Any, **kwargs: Any) -> Any:
        other = nte.UHD if self._edition() == nte.HD else nte.HD
        if self._read_version_file() is None and self._edition_complete(other):
            # A second whole game beside the one that plays. The live list says how big it is.
            size = directdl.plan_size(plan)
            here = self._edition_root() / nte.EXE.partition("/")[0]
            need = max(size.install, size.download) - diskspace.tree_bytes(here)
            try:
                diskspace.check_space(self.install_dir(), need)  # type: ignore[attr-defined]
            except BackendError as exc:
                old, new = other.upper(), self._edition().upper()
                raise BackendError(
                    f"{exc.message}. {old} stays until {new} is complete, so both need space. "
                    f"Free up space, or uninstall the game and install {new}. "
                    "Nothing was changed",
                    code=exc.code,
                ) from exc
        return super()._prepare_sync(plan, *args, **kwargs)  # type: ignore[misc]

    def _direct_status_parts(
        self, target: Path | None, incomplete: bool
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        additions, version, early = super()._direct_status_parts(target, incomplete)  # type: ignore[misc]
        pending = self._pending_edition()
        if early is None and pending is not None:
            for key in ("pending_game_files", "pending_voice_packs"):
                additions.pop(key, None)
            additions["update_available"] = True
            additions["pending_quality"] = pending
            additions["latest_version"] = f"{pending.upper()} files (Game edition in Settings)"
            with self._about(pending):
                sizes = self.published_install_sizes()  # type: ignore[attr-defined]
            if sizes is not None:
                additions["update_download_bytes"] = sizes[0]
                additions["update_disk_bytes"] = sizes[1]
        return additions, version, early

    # ---- the launcher -----------------------------------------------------

    def _pick_in_launcher(self) -> None:
        """Open the launcher on the edition that plays, once HD is or was a choice here."""
        root = self.install_dir()  # type: ignore[attr-defined]
        if self._own_folder() is None and managed_hd(root):  # type: ignore[attr-defined]
            self._write_category(CATEGORIES[self._playing_edition()])

    def _write_category(self, category: str) -> None:
        from .nte_updates import LAUNCHER_SETTINGS

        path = self.install_dir() / LAUNCHER_SETTINGS  # type: ignore[attr-defined]
        try:
            data = atomicfile.read_regular_bytes(path, max_bytes=1 << 20)
        except FileNotFoundError:
            data = b""
        except OSError as exc:
            log.warning("NTE: could not read the launcher's settings: %s", exc)
            return
        wanted = with_category(data, category)
        if wanted != data:
            try:
                atomicfile.write(path, wanted, make_parent=True)
            except OSError as exc:
                log.warning("NTE: could not pick the edition in the launcher: %s", exc)

    # ---- removing the edition that is no longer used ----------------------

    def current_quality(self) -> str:
        """The chosen edition; ``""`` where the launcher decides, not Nadare's setting."""
        if self._own_folder() is not None or self._updates_by_launcher():  # type: ignore[attr-defined]
            return ""
        return self._chosen_edition()

    def quality_complete(self, quality: str) -> bool:
        return self._edition_complete(quality)

    def other_quality_folders(self) -> list[tuple[str, Path, int]]:
        """The edition Nadare installed that is not the chosen one, once the chosen one is there."""
        root = self.install_dir()  # type: ignore[attr-defined]
        chosen = self._chosen_edition()
        if self._own_folder() is not None or not self._edition_complete(chosen):  # type: ignore[attr-defined]
            return []
        other = nte.UHD if chosen == nte.HD else nte.HD
        if other == nte.HD and not managed_hd(root):
            return []  # the launcher's folder
        folder = root / "hd" if other == nte.HD else root / nte.EXE.partition("/")[0]
        try:
            if not folder.is_dir() or folder.resolve() != root.resolve() / folder.name:
                return []  # never through a link
        except OSError:
            return []
        size = diskspace.tree_bytes(folder)
        return [(other, folder, size)] if size > 0 else []

    def remove_other_qualities(self, only: Iterable[str] | None = None) -> tuple[int, list[str]]:
        """Delete the unused edition; ``only`` names the ones the player agreed to."""
        self._refuse_if_running("removing files")  # type: ignore[attr-defined]
        with installlock.hold(
            self.install_dir(),  # type: ignore[attr-defined]
            BackendError,
            f"{self.display_name} is being downloaded or updated right now; remove the other "  # type: ignore[attr-defined]
            "edition when that has finished.",
        ):
            wanted = None if only is None else {str(name).lower() for name in only}
            freed, warnings = 0, []
            for edition, folder, size in self.other_quality_folders():
                if wanted is not None and edition not in wanted:
                    continue
                try:
                    # First: half-deleted files must not count as an installed edition, nor the
                    # launcher trust a list of files that are gone.
                    self._forget_edition(edition)
                    outcome = removal._rmtree_safely(folder)
                except OSError as exc:
                    warnings.append(removal._leftover_warning(folder, exc))
                    continue
                for mount in outcome.mounts:
                    warnings.append(f"{mount} is a separate mounted drive and was left alone")
                for path, exc in outcome.leftovers:
                    warnings.append(removal._leftover_warning(path, exc))
                if not folder.exists():
                    freed += size
            return freed, warnings

    def _drop_predownload(self) -> None:
        """Remove this edition's whole predownload: no version of it is wanted any more."""
        root = self._predownload_cache_root()  # type: ignore[attr-defined]
        try:
            info = os.lstat(root)
            if stat.S_ISLNK(info.st_mode):
                root.unlink()  # only the link, never what it points at
            elif stat.S_ISDIR(info.st_mode):
                shutil.rmtree(root)
        except FileNotFoundError:
            pass
        except OSError:
            log.debug("NTE: could not remove %s", root, exc_info=True)
        self._predownload_state_path().unlink(missing_ok=True)  # type: ignore[attr-defined]

    def _forget_edition(self, edition: str) -> None:
        with self._about(edition):
            self._move_launcher_records("this edition is being removed")  # type: ignore[attr-defined]
            state = self.install_dir() / directdl.STATE_DIR  # type: ignore[attr-defined]
            (state / f"files-{self._installed_tag()}.json").unlink(missing_ok=True)
            self._version_path().unlink(missing_ok=True)
            self._drop_predownload()
        if edition == nte.HD:
            self._write_category(CATEGORIES[nte.UHD])  # the last time Nadare touches it


__all__ = [
    "CATEGORIES",
    "DEFAULT",
    "OPTION",
    "OPTION_KEY",
    "NteEditionMixin",
    "edition_folder",
    "managed_hd",
    "with_category",
]
