# SPDX-License-Identifier: GPL-3.0-or-later
"""The sizes of a pending update, cached by the background update check (#1966, #1967).

Resolving a plan needs the network, and ``status()`` must never do that. The background check
already resolves the plan to learn the published version, so it also records what that plan
weighs; the pages and the install check read the record and nothing else.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...core import directdl, diskspace, endfieldpatch, kuropatch, sophon

#: Keys of the cached published record (the ``yostar-latest`` JSON).
DOWNLOAD_KEY = "download_bytes"
INSTALL_KEY = "install_bytes"
#: The publisher's own update from the installed version; present (maybe 0) only when the
#: source publishes such a figure. Its presence is what makes it the update's figure, so a
#: Kuro game that offers no patch gets no line instead of the whole game's size.
PUBLISHER_KEY = "publisher_bytes"
DISK_KEY = "disk_bytes"
#: The installed version those publisher figures were read for: an update since then makes
#: them another version's numbers.
FROM_KEY = "from_version"
#: A plan flag: its download total is also the update's download (see directdl).
FULL_UPDATE_KEY = directdl.FULL_UPDATE_KEY


class PublishedSizesMixin:
    """Mixin for :class:`~nadare.backends.winegame.WineGameBackend`; see the module text."""

    def _installed_version(self) -> str:
        record = self._read_version_file()
        return str(record.get("version") or "") if record else ""

    def _published_sizes(self, plan: Any) -> dict[str, Any]:
        """What to cache with the published version: a direct plan's own figures."""
        if not isinstance(plan, directdl.Plan):
            return {}
        size = directdl.plan_size(plan)
        sizes: dict[str, Any] = {}
        if size.download > 0:
            sizes[DOWNLOAD_KEY] = size.download
        install = size.install
        if install > 0 and directdl.plan_install_is_floor(plan):
            # The archive bytes stand in for what they unpack to; the backend's measured hint
            # is the better figure when it is larger (#2374).
            install = max(install, int(getattr(self, "install_size_hint", 0) or 0))
        if install > 0:
            sizes[INSTALL_KEY] = install
        extra = plan.extra if isinstance(plan.extra, Mapping) else {}
        if kuropatch.EXTRA_KEY in extra:
            # Kuro publishes its own update; without an entry for the installed version it
            # publishes nothing, and the plan's total is a full install, never an update.
            installed = self._installed_version()
            publisher = kuropatch.published_size(plan, installed)
            sizes[PUBLISHER_KEY] = publisher.download_bytes
            sizes[DISK_KEY] = publisher.disk_bytes
            sizes[FROM_KEY] = installed
        elif isinstance(extra.get(endfieldpatch.EXTRA_KEY), endfieldpatch.PatchInfo):
            # Endfield's patch from the installed version: its download, and the peak of the
            # parts beside what they unpack to (#1936). Another version's patch sizes nothing.
            patch = extra[endfieldpatch.EXTRA_KEY]
            installed = self._installed_version()
            if patch.from_version == installed:
                sizes[PUBLISHER_KEY] = patch.package_size
                sizes[DISK_KEY] = patch.total_size
                sizes[FROM_KEY] = installed
        elif extra.get(FULL_UPDATE_KEY) is True and size.download > 0:
            # The whole download again; streamed into place, so no free-space figure.
            sizes[PUBLISHER_KEY] = size.download
            sizes[FROM_KEY] = self._installed_version()
        elif extra.get("incremental") is True and size.download > 0:
            # A directory diff needs room for the patch and what it writes beside the old
            # install; its unchanged files stay where they are (#2888).
            sizes[PUBLISHER_KEY] = size.download
            deltas = [archive for archive in plan.archives if archive.delta is not None]
            if deltas:
                root = self.install_dir()
                written = sum(directdl.delta_space(archive, root) for archive in deltas)
            else:
                written = _int(extra.get("installed_size")) or size.install
            if written > 0:
                sizes[DISK_KEY] = size.download + written
            sizes[FROM_KEY] = self._installed_version()
        elif plan.sophon:
            # A Sophon update through the publisher's diffs (#1937): their size, but only when
            # every package has diffs from what is installed. A package without them takes the
            # chunk path, which nothing here can weigh, so then there is no figure at all.
            root = self.install_dir()
            diffs = [sophon.patch_download_bytes(pkg, root) for pkg in plan.sophon]
            if all(size is not None for size in diffs):
                sizes[PUBLISHER_KEY] = sum(size or 0 for size in diffs)
                sizes["update_download_estimate"] = True
                sizes[FROM_KEY] = self._installed_version()
        return sizes

    def published_install_sizes(self) -> tuple[int, int] | None:
        """``(download, install)`` the last check found for this game, or ``None``."""
        latest = self._read_latest()
        if latest is None:
            return None
        download = _int(latest.get(DOWNLOAD_KEY))
        install = _int(latest.get(INSTALL_KEY))
        if download <= 0 and install <= 0:
            return None
        return download, max(install, download)

    def published_update_sizes(self) -> dict[str, int]:
        """The pending update's download and free-space need; the cache only, no network."""
        latest = self._read_latest()
        if latest is None:
            return {}
        # Only a publisher's own patch entry, or a plan whose update is its whole download,
        # sizes an update. Otherwise a plan's totals weigh a full install (a Sophon
        # package's stats are the whole game), so they never stand in.
        if PUBLISHER_KEY not in latest or not self._publisher_fresh(latest):
            return {}
        download = _int(latest.get(PUBLISHER_KEY))
        disk = _int(latest.get(DISK_KEY))
        sizes: dict[str, Any] = {}
        if download > 0:
            sizes["update_download_bytes"] = download
            if latest.get("update_download_estimate") is True:
                sizes["update_download_estimate"] = True
        if disk > 0:
            sizes["update_disk_bytes"] = disk
        return sizes

    def _publisher_fresh(self, latest: Mapping[str, Any]) -> bool:
        """Whether the cached publisher figures were read for the version installed now."""
        installed = self._installed_version()
        return bool(installed) and str(latest.get(FROM_KEY) or "") == installed

    def update_space_needed(self) -> int:
        """Free bytes the publisher's own update from the installed version needs, else 0."""
        latest = self._read_latest()
        if latest is None or not self._publisher_fresh(latest):
            return 0
        return _int(latest.get(DISK_KEY))

    def _refuse_if_no_space(self) -> None:
        """Refuse an update the publisher's own figures say cannot fit (#1966).

        Called before anything is written. A need of 0 (no publisher figure, or nothing
        cached yet) leaves the decision to the per-file checks of the sync itself.
        """
        need = self.update_space_needed()
        if need > 0:
            diskspace.check_space(self.install_dir(), need)


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0
