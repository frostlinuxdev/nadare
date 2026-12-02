# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Azur Promilia (JP), installed from the shared Yostar manifest feed."""

from collections.abc import Callable
from pathlib import Path

from ..core import launchargs
from ..core.diskspace import human_size
from ..core.sandboxed import FREE_SPACE_SANDBOX_HELP, sandbox_off_by_default
from .arknights import ArknightsBackend
from .direct import DirectBackend
from .wine import stream

KIND = "azurpromilia-jp-yostar"
DEFAULT_INSTALL_SUBDIR = Path("drive_c/YostarGames/AZUPRO_JP")

#: The publisher's manifest total (every file): what a fresh install downloads and keeps.
INSTALLED_BYTES = 84_158_595_039

#: The publisher's launcher passes these start params; without them the game says to use the
#: launcher. They stay when the player adds Launch arguments (#2041).
LAUNCH_ARGS = ("-start=azurpromilia_launcher",)


class AzurPromiliaBackend(ArknightsBackend):
    kind = KIND
    game_tag = "AZUPRO_JP"
    display_name = "Azur Promilia (JP)"
    install_subdir = DEFAULT_INSTALL_SUBDIR
    direct_exe = "AzurPromiliaJP.exe"
    launcher_names = (direct_exe,)
    install_size_hint = INSTALLED_BYTES
    # No game-specific display or presentation workaround has been verified.
    default_display = "x11"
    dxvk_config = ""
    #: Off until the Sandbox reports the real free space (#2045): the game's own
    #: downloader stops at "Disk space insufficient" inside it.
    sandbox_default_on = False
    options = sandbox_off_by_default(
        DirectBackend.options
        + tuple(
            option
            for option in ArknightsBackend.options
            if option.key in {"manifest_index", "manifest_file", "media_file"}
        ),
        FREE_SPACE_SANDBOX_HELP,
    )
    news_source = None
    official_image_hosts = ("webusstatic.yo-star.com", "launcher-pkg-azupro-jp.yo-star.com")
    page_notice = (
        f"Japanese client from Yostar. It is about {human_size(INSTALLED_BYTES)}, needs a "
        "Japanese Yostar account, and ships the publisher's anti-cheat. It runs on Linux today, "
        "but a publisher update could break it.",
        "https://azurpromilia.jp/",
        "Official site",
    )

    def launch_extra_args(self) -> list[str]:
        return launchargs.with_required(LAUNCH_ARGS, self._extra_args("launch_args"))

    def run_in_prefix(
        self,
        args: list[str],
        cwd: Path,
        on_start: Callable[[], None] | None = None,
        *,
        sandbox: bool = False,
        read_only=(),
    ) -> int:
        """Run a Windows program inside this game's own prefix and runner; its exit code.

        ``on_start`` fires once the command is built: building it can copy the Steam Runtime
        first, with its own step line, so the caller's "now open" line must come after it.
        ``sandbox``: in the Sandbox with no network, whatever the game's own switch says
        (torikushiii's patcher, #2054); ``read_only`` files (its exe) stay readable there.
        """
        self.prepare_prefix()  # a pin bump: never build a command on a runner not set up
        if not sandbox:
            cmd, env = self._prefix_command(args)
        else:
            cmd, env = self._prefix_command(args, sandboxed=True)
        # umu shares the install path with the Steam Runtime container; left alone it is the
        # tool's own folder (Nadare's cache), and a game outside the home folder, /mnt or
        # /media was missing in there: CPDD's C: link pointed nowhere (#2101).
        env = {**env, "STEAM_COMPAT_INSTALL_PATH": str(cwd)}
        if sandbox:
            cmd, env = self._secure_wrap(
                cmd,
                env,
                subject="patcher",
                read_only=tuple(read_only),
                links=False,
                force=True,
                network=False,
            )
        if on_start is not None:
            on_start()
        try:
            return stream(cmd, env, on_line=self._on_line, cancel=self.ctx.cancel, cwd=cwd)
        finally:
            # Direct ``proton run`` returns before Wine ends: the patcher may still be writing
            # when its edits are recorded (b29 final review).
            self._wait_for_direct_proton(cmd, env)

    def prepare_prefix(self) -> None:
        """Set up the game's runner before a third-party tool touches anything (b29 review).

        A player who upgrades to a new runner pin and applies a translation before pressing
        Play had the old KiboTL patch taken out, then "the Proton runner ... is not set up".
        """
        self._ensure_default_runner(strict=True)
