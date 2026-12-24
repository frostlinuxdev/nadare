# SPDX-License-Identifier: GPL-3.0-or-later
"""Scope space checks and prepared patches to one automatic download (#2375)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import autoupdate, background_space, directdl, diskspace, kuropatch
from ..core.backends import BackendError
from ..core.events import Cancelled

log = logging.getLogger(__name__)


class BackgroundDownloadMixin:
    background: background_space.Guard | None = None
    _background_patches: kuropatch.PatchPlan | None = None
    #: The patches the space check of this run read, so they are not fetched twice.
    _checked_patches: kuropatch.PatchPlan | None = None

    @contextmanager
    def automatic_download(self) -> Iterator[None]:
        if not autoupdate.enabled(self.ctx.profile):
            raise Cancelled()
        install = max(self.install_size_hint or 0, diskspace.live_install_size(self))
        with background_space.Guard(self.ctx, self.install_dir(), self.game_tag, install) as guard:
            self.background = guard
            try:
                yield
            finally:
                self.background = None
                self._background_patches = None

    def _background_predownload_files(
        self, plan: directdl.Plan, cache: Path, files: list[directdl.RemoteFile] | None
    ) -> list[directdl.RemoteFile] | None:
        assert self.background is not None
        root = self.install_dir()
        if files is None and not plan.sophon:
            files = directdl.plan_missing(plan, root, cancel=self.ctx.cancel)[0]
        self.background.require(
            background_space.predownload_peak(plan, root, cache, self.ctx.cancel, files)
        )
        return files

    def _check_background_update(
        self,
        plan: directdl.Plan,
        update: tuple[str, str] | None,
        workers: int,
        chunk_cache: Path | None,
        trusted: dict[str, dict[str, Any]] | None,
    ) -> None:
        if self.background is None:
            return
        if update is None or self._direct_extra_plan(plan) is not None:
            raise BackendError(background_space.UNKNOWN, code=4)
        if kuropatch.EXTRA_KEY in plan.extra:
            try:
                self._background_patches = kuropatch.prepare(
                    plan, update[0], self._patch_fetch
                )
            except directdl.DirectError as exc:
                # The update itself then takes whole files, so the check counts those (#2597).
                self._background_patches = None
                log.info("%s: no update patch: %s", self.game_tag, exc)
        self.background.check_update(
            plan, update[0], self._patch_fetch, workers=workers,
            patches=self._background_patches, chunk_cache=chunk_cache, trusted=trusted,
        )
        self.ctx.cancel.raise_if_cancelled()

    def _check_patch_update_space(
        self,
        plan: directdl.Plan,
        update: tuple[str, str] | None,
        workers: int,
        chunk_cache: Path | None,
    ) -> None:
        """Refuse a patch update that cannot finish, before a game file changes (#2826).

        Patches that ran out of room part-way left the rest to a full download that had no
        room either. A figure that cannot be worked out leaves it to the checks of each step.
        """
        self._checked_patches = None
        if self.background is not None or update is None or not update[0]:
            return
        if update[0] == update[1] or kuropatch.EXTRA_KEY not in (plan.extra or {}):
            return
        root = self.install_dir()
        try:
            patches = kuropatch.prepare(plan, update[0], self._patch_fetch)
            free = diskspace.free_bytes(root)
            need = kuropatch.space_needed(
                patches, plan, root, free,
                workers=workers, cache=chunk_cache, cancel=self.ctx.cancel,
            )
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - no figure is not a reason to refuse
            log.info("%s: could not work out the update's space: %s", self.game_tag, exc)
            return
        self._checked_patches = patches  # also when none can be used: the answer is the same
        if patches.groups:
            diskspace.check_space(root, need, margin=0)  # the figure has its own spare room
