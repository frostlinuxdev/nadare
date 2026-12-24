# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Tower of Fantasy, installed from its public file list."""

from pathlib import Path

from ..core import nte_launcher
from ..core.backends import BackendError
from ..core.sources import tof
from .direct import GB, DirectBackend, game_subdir, publish_game_exports
from .direct_patches import ObjectPatchMixin
from .launcher_guard import PublisherLauncherGuard

#: The finished install (the Store's figure).
TOF_INSTALLED_BYTES = int(131.0 * GB)
#: What a fresh install downloads.
TOF_DOWNLOAD_BYTES = int(132.8 * GB)


class TofBackend(PublisherLauncherGuard, ObjectPatchMixin, DirectBackend):
    game_process_names = ("QRSL.exe",)
    #: Perfect World's launcher patches the game in place: no Update/Repair while it runs.
    launcher_process_names = ("HottaLauncher.exe",)
    kind = "direct-tof"
    game_tag = "tof"
    display_name = "Tower of Fantasy"
    install_subdir = game_subdir("TowerOfFantasy")
    direct_exe = tof.EXE
    launcher_names = (direct_exe,)
    install_size_hint = TOF_INSTALLED_BYTES
    download_size_hint = TOF_DOWNLOAD_BYTES
    #: No unpacked archive is kept beyond the downloads, so the download figure is the floor.
    install_space_hint = TOF_DOWNLOAD_BYTES
    plan_factory = staticmethod(tof.resolve)
    #: The launcher has an embedded browser for login and news; as with NTE, XWayland is the
    #: safe default. ``display: wayland`` still wins.
    default_display = "x11"
    page_notice = (
        "",
        "https://www.toweroffantasy-global.com/",
        "Official site",
    )

    def _direct_argv(self, target: Path) -> list[str]:
        try:
            launcher = nte_launcher.ensure_tof_launcher(
                self.install_dir(), data_dir=self._data_dir(),
                emit=self.ctx.emit, cancel=self.ctx.cancel,
            )
        except nte_launcher.TofLauncherError as exc:
            raise BackendError(f"cannot prepare the Tower of Fantasy launcher: {exc}") from exc
        self.info("ToF: starting the publisher launcher (/autoplay starts the game)")
        return [str(launcher), "/launcher", "/autoplay", *super()._direct_argv(target)[1:]]


publish_game_exports(__name__, globals())
