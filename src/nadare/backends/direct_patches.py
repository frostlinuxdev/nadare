# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Per-object update patches from a publisher's file list (ToF, NTE, Snowbreak; #1961, #1963).

Tower of Fantasy and NTE carry one patch per changed object beside their file list
(``lastdiff.bin``, see :mod:`nadare.core.lastdiff`); Snowbreak's manifest names the base md5
and the diff object of a pak. Applying the patches is a speed-up in front of the whole-file
sync the direct backend always runs, so this mixin only hands the plan to the core module:
whatever a patch could not produce is still downloaded whole, object by object.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ..core import directdl, lastdiff


class ObjectPatchMixin:
    """Applies a plan's per-object patch rows before the whole-file sync."""

    def _apply_update_patches(
        self,
        plan: directdl.Plan,
        installed: str,
        changed: threading.Event,
        cache: Path | None = None,
    ) -> tuple[str, ...]:
        extra = plan.extra if isinstance(plan.extra, dict) else {}
        if lastdiff.EXTRA_KEY not in extra:
            # The other publishers' patch kinds stay reachable (the base class's own hook).
            return super()._apply_update_patches(  # type: ignore[misc]
                plan, installed, changed, cache
            )
        self._patch_numbers["patch_bytes"] = lastdiff.update(
            plan,
            self.install_dir(),
            self.display_name,
            emit=self.ctx.emit,
            cancel=self.ctx.cancel,
            changed=changed,
            cache=cache,
        )
        return ()

    def _predownload_files(
        self,
        plan: directdl.Plan,
        installed: str,
    ) -> list[directdl.RemoteFile] | None:
        if not lastdiff.rows_of(plan):
            return super()._predownload_files(plan, installed)  # type: ignore[misc,no-any-return]
        return lastdiff.ahead(plan, self.install_dir(), cancel=self.ctx.cancel)


__all__ = ["ObjectPatchMixin"]
