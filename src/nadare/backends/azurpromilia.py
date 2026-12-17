# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Azur Promilia (JP), installed from the shared Yostar manifest feed."""

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path

from ..core import atomicfile, diewithparent, launchargs, nativedll, runtimewatch
from ..core.backends import BackendError, Option
from ..core.config import as_bool, profile_value
from ..core.diskspace import human_size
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

#: The official launcher's own file in the game folder; it records the installed ``version``.
LAUNCHER_CONFIG = "game-launcher-config.json"
#: The real file is a few hundred bytes; anything this large is not it.
_LAUNCHER_CONFIG_MAX = 64 * 1024
#: Dotted numbers only ("1.0.3"), at most 4 parts of up to 6 digits.
_VERSION_RE = re.compile(r"\A\d{1,6}(?:\.\d{1,6}){1,3}\Z")


def read_launcher_version(install_dir: Path | str | None) -> str | None:
    """``version`` from the official launcher's config, or ``None`` if absent or unusable (#2281).

    Read only, never written. A link, an oversized or undecodable file, another game's ``tag``,
    the copy Nadare writes for CPDD (``written_by``), or a version that is not plain dotted
    numbers all give ``None``.
    """
    if not install_dir:
        return None
    path = Path(install_dir) / LAUNCHER_CONFIG
    try:
        raw = atomicfile.read_regular_bytes(path, max_bytes=_LAUNCHER_CONFIG_MAX)
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "written_by" in data:
        return None
    if "tag" in data and data["tag"] != AzurPromiliaBackend.game_tag:
        return None
    version = data.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version.strip()):
        return None
    return version.strip()


class AzurPromiliaBackend(ArknightsBackend):
    kind = KIND
    game_tag = "AZUPRO_JP"
    display_name = "Azur Promilia (JP)"
    install_subdir = DEFAULT_INSTALL_SUBDIR
    direct_exe = "AzurPromiliaJP.exe"
    launcher_names = (direct_exe,)
    install_size_hint = INSTALLED_BYTES
    imported_version_reader = staticmethod(read_launcher_version)
    # No game-specific display or presentation workaround has been verified.
    default_display = "x11"
    dxvk_config = ""
    options = DirectBackend.options + tuple(
        option
        for option in ArknightsBackend.options
        if option.key in {"manifest_index", "manifest_file", "media_file"}
    )
    options += (
        Option(
            "disable_thp", "Turn off transparent huge pages", "bool",
            "Try this if Azur Promilia runs slowly. It affects only this game.",
            default=False, advanced=True,
        ),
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

    def _secure_wrap(self, argv, env, **kwargs):
        command, env = super()._secure_wrap(argv, env, **kwargs)
        enabled = as_bool(profile_value(self.ctx.profile, "disable_thp"), default=False)
        if kwargs.get("subject", "game") != "game" or not enabled:
            return command, env
        helper = [sys.executable, "-m", diewithparent.__name__, "--disable-thp"]
        # A portal starts a separate process tree. Apply the flag inside its sandbox (#2527).
        if "flatpak-spawn" in command and "--env-fd=3" in command:
            start = command.index("--env-fd=3") + 2
            return [*command[:start], *helper, *command[start:]], env
        return [*helper, *command], env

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
        dll_overrides: tuple[str, ...] = (),
    ) -> int:
        """Run a Windows program inside this game's own prefix and runner; its exit code.

        ``on_start`` fires once the command is built: building it can copy the Steam Runtime
        first, with its own step line, so the caller's "now open" line must come after it.
        ``sandbox``: in the Sandbox with no network, whatever the game's own switch says
        (torikushiii's patcher, #2054); ``read_only`` files (its exe) stay readable there.
        ``dll_overrides``: extra ``WINEDLLOVERRIDES`` entries for this tool only (#2131).
        """
        self.prepare_prefix()  # a pin bump: never build a command on a runner not set up
        if not sandbox:
            cmd, env = self._prefix_command(args)
        else:
            cmd, env = self._prefix_command(args, sandboxed=True)
        # umu shares the install path with the Steam Runtime container; left alone it is the
        # tool's own folder (Nadare's cache), and a game outside the home folder, /mnt or
        # /media was missing in there: CPDD's C: link pointed nowhere (#2101). The folder above
        # the game is shared, not the game folder: on the root disk (/data/...) a shared game
        # folder is a mount point in the container, which Wine reports as a reparse point and
        # CPDD refuses. Never the root itself, and the Sandbox keeps the game folder only.
        shared = cwd if sandbox or cwd.parent == Path(cwd.anchor) else cwd.parent
        env = {**env, "STEAM_COMPAT_INSTALL_PATH": str(shared)}
        if dll_overrides:
            env["WINEDLLOVERRIDES"] = nativedll.merge_winedlloverrides(
                str(env.get("WINEDLLOVERRIDES") or ""), dll_overrides
            )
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
        try:
            if on_start is not None:
                on_start()
            # This run's own output: umu can fail before the program starts and still exit 0,
            # which read as "closed without changing the game files" (#2330).
            watch = runtimewatch.RuntimeWatch()

            def on_line(line: str) -> None:
                watch.feed(line)
                self._on_line(line)

            code = stream(cmd, env, on_line=on_line, cancel=self.ctx.cancel, cwd=cwd)
            if watch.umu_prefix_failed or watch.umu_setup_failed:
                name = Path(args[0]).name if args else "The program"
                raise BackendError(watch.explain(f"{name} could not be started."))
            return code
        finally:
            # Direct ``proton run`` returns before Wine ends: the patcher may still be writing
            # when its edits are recorded (b29 final review).
            try:
                self._wait_for_direct_proton(cmd, env)
            finally:
                if sandbox:
                    self._cleanup_sandbox()

    def prepare_prefix(self) -> None:
        """Set up the game's runner before a third-party tool touches anything (b29 review).

        A player who upgrades to a new runner pin and applies a translation before pressing
        Play had the old KiboTL patch taken out, then "the Proton runner ... is not set up".
        """
        self._ensure_default_runner(strict=True)
