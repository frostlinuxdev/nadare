# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Wine/Proton game backend shared by the direct-download and launcher games.


This is the neutral half of the Arknights backend: prefix and runner handling,
launch-command construction, process detection, installer download/run and the
common lifecycle.  The Yostar-specific manifest machinery stays in
:mod:`nadare.backends.arknights`.
"""


from __future__ import annotations

import logging
import shutil
import time as time  # noqa: E402, F401
from pathlib import Path
from typing import Any

from ..core import (
    diskspace,
    fastexit,
    fstype,
    graphics,
    pairedstorage,
    paths,
    prefixguard,
    prefixmove,
    runners,
    runtimewatch,
    steamowned,
    storage,
    umunoise,
)

# Names that tests and callers reach through this module; the code using them moved to
# winegame_parts/ (#1248). Re-exported so ``winegame.X`` is the same object.
from ..core import download as download  # noqa: E402, F401
from ..core import hostlibs as hostlibs  # noqa: E402, F401
from ..core import umu as umu  # noqa: E402, F401
from ..core import vcredist as vcredist  # noqa: E402, F401
from ..core.backends import (
    BackendContext,
    BackendError,
    BackendNotInstalled,
    BackendUnsupported,
    GameBackend,
    Status,
    wine_prefix,
)
from ..core.events import Event, mask
from ..core.gameversion import version_older, versions_equal
from ..core.i18n import translate as tr
from ..core.prefixtools import PrefixToolsMixin
from ..core.sandboxed import SandboxMixin
from .arknights_news import IMAGE_HOSTS
from .wine import (
    GamePidsMixin,
    ProcessQuery,
    environ_of,  # noqa: F401 - re-exported: tests and callers reach it through this module
    path_option,
    profile_setting,
    running_elsewhere,
    scan_pids,
    stream,
)
from .winegame_parts.installer import (
    InstallerMixin,
)
from .winegame_parts.launching import (
    _SEARCH_MAX_DEPTH,
    _SEARCH_MAX_DIRS,
    LaunchingMixin,
)
from .winegame_parts.runner import (
    RunnerMixin,
)
from .winegame_parts.shared import (
    _atomic_write_json,
)
from .winegame_parts.sizes import (
    PublishedSizesMixin,
)
from .winegame_parts.versions import (
    _UPDATE_LINE,
    INSTALL_MARKER,
    UPDATE_CHECK_INTERVAL,
    VERSION_FILE,
    VersionsMixin,
    _marker_version,
)

log = logging.getLogger(__name__)


#: Official endpoint returning the current Windows client download link.
INSTALLER_API = "https://www.arknights.global/api/resource/game-download-link?index=1&size=999"


#: Pinned fallback used when the profile and the API both fail to yield a URL.
#: TODO: refresh this when Yostar ships a new launcher release.
DEFAULT_INSTALLER_URL = (
    "https://launcher-pkg-ark-en.yo-star.com/install_pkg/game_launcher/"
    "Arknights_EN/Arknights_EN_Gamelauncher-1.8.1-setup.exe"
)


#: Default launcher tree under the prefix (the launcher's own default sub-path
#: is ``YostarGames/Arknights_EN``).
DEFAULT_INSTALL_SUBDIR = Path("drive_c/YostarGames/Arknights_EN")


#: Candidate launcher executable names, preferred first.  The guide's client
#: used ``game launcher.exe``; newer builds ship ``Arknights_EN_Gamelauncher.exe``.
LAUNCHER_NAMES = (
    "game launcher.exe",
    "Arknights_EN_Gamelauncher.exe",
    "Arknights_EN.exe",
    "Arknights.exe",
    "launcher.exe",
)


#: Marks "look the launcher up" for `_patterns` (``None`` already means "not installed").
_SEARCH = object()


#: Profile key recording the prefix an install actually used. Uninstall only
#: removes a prefix inside the profile data dir or one that matches this record,
#: so a crafted/imported ``prefix`` cannot delete an unrelated tree.
INSTALLED_PREFIX_KEY = "installed_prefix"


KIND = "arknights-yostar"


#: Public name for sibling backends (the layering rule keeps ``_`` names private).
atomic_write_json = _atomic_write_json


class OlderFileList(BackendError):
    """A list refused by sync cannot tell us whether installed files are damaged."""

    def __init__(self, message: str, offered: object, installed: object) -> None:
        super().__init__(message)
        self.check_message = (
            f"Nadare's file list ({offered}) is older than the installed game ({installed}). "
            "Files cannot be checked yet. Wait for the list to catch up or update Nadare."
        )


class WineGameBackend(
    GamePidsMixin,
    InstallerMixin,
    LaunchingMixin,
    RunnerMixin,
    PublishedSizesMixin,
    VersionsMixin,
    SandboxMixin,
    PrefixToolsMixin,
    GameBackend,
):
    unofficial_notice = True
    supports_remake_prefix = True
    uses_wine_prefix = True
    install_size_hint = int(3.5 * 1024**3)

    #: Display driver when the profile says ``auto``: ``wayland`` or ``x11``.
    default_display = "wayland"
    #: Default ``DXVK_CONFIG``. DXVK 3.1.1's VK_EXT_present_timing path makes
    #: the client hang on its first present (issue #136); older DXVK ignores the
    #: unknown key. A profile ``extra_env`` DXVK_CONFIG overrides it.
    dxvk_config = "dxvk.enablePresentTiming = False"
    kind = KIND
    #: Run the real Microsoft VC++ installer in the prefix. Off by default.
    vcredist_default = False

    #: Game tag used for signed API calls / manifests.
    game_tag = "Arknights_EN"
    display_name = "Arknights"

    #: Default install sub-path and launcher candidates, overridable per game.
    install_subdir: Path = DEFAULT_INSTALL_SUBDIR
    launcher_names: tuple[str, ...] = LAUNCHER_NAMES
    game_process_names: tuple[str, ...] = ()
    #: How long the game must stay gone before its launcher is closed after Play.
    game_closed_grace_seconds: float = 3.0
    #: Programs of a publisher launcher that patch the game; while one runs after the game
    #: closed, the launcher is not closed yet (at most ``launcher_patch_wait_seconds``).
    launcher_patcher_names: tuple[str, ...] = ()
    launcher_patch_wait_seconds: float = 4 * 3600.0
    #: The game itself for the launch sheet's first-frame gate (#1821 round 3). Kept apart
    #: from ``game_process_names``, which also drives the Flatpak run lock and the auto-stop.
    #: Empty means ``game_process_names``.
    first_frame_process_names: tuple[str, ...] = ()
    #: Processes a launch starts that are not the game (a windowless host that runs first).
    game_process_exclude: tuple[str, ...] = ()
    direct_exe: str = "Arknights.exe"
    #: Installer defaults and trust, overridable by launcher-only games.
    default_installer_url: str = DEFAULT_INSTALLER_URL
    installer_api: str | None = INSTALLER_API
    #: Pin document tag for this game's installer, when the index publishes one.
    installer_pin_tag: str | None = None

    #: A non-strict runner setup failure, kept so a new prefix never falls back
    #: to a bare ``wine`` that is not installed (or not wanted).
    _runner_setup_error: Exception | None = None

    #: Official image hosts, overridden by games with their own news source.
    official_image_hosts = IMAGE_HOSTS

    def __init__(self, ctx: BackendContext) -> None:
        super().__init__(ctx)
        self._watch = runtimewatch.RuntimeWatch()

    def _run_unwrapped(self, argv: list[str], env: dict[str, str], *, on_line) -> int:  # noqa: ANN001
        """A setup step outside the Sandbox (core/sandboxed.py asks for umu's runtime first)."""
        return stream(argv, env, on_line=on_line, cancel=self.ctx.cancel)

    def _on_line(self, line: str) -> None:
        self._watch.feed(line)
        self.info(mask(line))

    def _begin_game_output(self) -> None:
        """A game run starts: umu-run's Stop traceback is folded into one line (#675)."""
        self._stop_noise = umunoise.StopNoiseFilter()

    def _on_game_line(self, line: str) -> None:
        self._watch.feed(line)
        for out in self._stop_noise.feed(line):
            self.info(mask(out))

    def _end_game_output(self) -> None:
        for out in self._stop_noise.flush():
            self.info(mask(out))

    def _data_dir(self) -> Path:
        return self.ctx.data_dir()

    def prefix(self) -> Path:
        # A pure path (#1465): status() asks for it; _ensure_prefix creates it with its parents.
        return wine_prefix(self.ctx.profile, self.ctx.data_path())

    def install_dir(self) -> Path:
        configured = path_option(profile_setting(self.ctx.profile, "install_dir"))
        if configured is not None:
            return configured
        return self.prefix() / self.install_subdir

    def _sandbox_prefix(self) -> Path:
        return self.prefix()

    def _sandbox_game_dir(self) -> Path | None:
        return self.install_dir()

    def cache_dir(self) -> Path:
        return paths.cache_dir() / KIND

    def direct_target(self) -> Path | None:
        """The game exe a direct install/launch uses (profile override wins)."""
        raw = profile_setting(self.ctx.profile, "exe_name") or profile_setting(
            self.ctx.profile, "launch_exe"
        )
        if raw:
            return path_option(raw, base=self.install_dir())
        return self.install_dir() / self.direct_exe

    def manifest_source(self) -> str:
        """The configured manifest URL/file; only the Yostar backend has one, so ``""`` here."""
        return ""

    #: Errors a manifest comparison may raise that ``verify`` and ``repair`` handle instead of
    #: letting them propagate. Only the Yostar backend has a manifest, so nothing by default.
    _manifest_errors: tuple[type[BaseException], ...] = ()

    def _manifest_error(self, exc: Exception) -> BackendError:
        """Only the Yostar backend has a manifest; direct mode never reaches this."""
        raise NotImplementedError

    def _load_manifest(self) -> Any:
        """Only the Yostar backend has a manifest; direct mode never reaches this."""
        raise NotImplementedError

    def _missing_entries(self, *, verify: bool = True) -> list[Any]:
        """Only the Yostar backend has a manifest; direct mode never reaches this."""
        raise NotImplementedError

    def _running_elsewhere(self) -> bool:
        """Another Flatpak instance launched this prefix's game."""
        return running_elsewhere(self.ctx, self.prefix())

    def _game_running(self) -> bool:
        """The game's processes run here, or another Flatpak window started it (#1455 R4-4)."""
        return bool(
            scan_pids(self._running_patterns())
            or (not self.game_process_names and self._running_elsewhere())
        )

    def _refuse_if_running(self, what: str) -> None:
        """Stop before replacing game files under a running game (#933)."""
        if self._game_running():
            raise BackendError(f"Stop the game before {what}", 8)
        self._refuse_if_steam_managed()

    def _steam_managed(self) -> bool:
        """A direct install in a folder Steam installed and keeps up to date (#1943)."""
        return self.direct_mode() and steamowned.steam_folder(self.install_dir()) is not None

    def _refuse_if_steam_managed(self) -> None:
        """Never write to Steam's copy of the game: Steam would download it again (#1943)."""
        if self._steam_managed():
            raise BackendError(f"{self.display_name}: {steamowned.MESSAGE}. Nothing was changed.")

    def _installed_version(self) -> str | None:
        record = self._read_version_file()
        return str(record["version"]) if record else None

    def _plan_is_older(self, plan_version: object) -> bool:
        """A plan older than the recorded install: a stale index, never an update (#1960)."""
        return version_older(plan_version, self._installed_version())

    def _plan_not_newer(self, plan_version: object) -> bool:
        """The recorded version itself, or an older one (nothing to predownload)."""
        return str(plan_version) == self._installed_version() or self._plan_is_older(plan_version)

    def _refuse_downgrade(self, plan_version: object) -> None:
        """Stop before a sync would take the recorded install back to an older version (#1960).

        A stale index (WuWa's older single-list index said 3.7.1 while 3.8.0 was out) would
        otherwise re-download the whole game and remove the newer files.
        """
        installed = self._installed_version()
        if version_older(plan_version, installed):
            raise OlderFileList(
                f"{self.display_name}: the download information offers {plan_version}, which is "
                f"older than the installed {installed}. Nothing was changed. The publisher's "
                "index may be out of date; try again later or update Nadare.",
                plan_version,
                installed,
            )

    def _sync_direct(self) -> dict[str, Any]:
        """Only the Yostar backend has a manifest; direct mode never reaches this."""
        raise NotImplementedError

    #: Environment names a launch log reports: Nadare's own plus what shapes a game's graphics.
    _LAUNCH_ENV_PREFIXES = (
        "WINE",
        "PROTON",
        "STEAM_",
        "DXVK",
        "VKD3D",
        "UMU",
        "GAMEID",
        "STORE",
        "MESA",
        "RADV",
        "__GL",
        "DRI_PRIME",
        "SDL_",
        "WAYLAND_DISPLAY",
        "DISPLAY",
        "XDG_SESSION_TYPE",
        "LD_LIBRARY_PATH",
        "LOCPATH",
        "PRESSURE_VESSEL_GENERATE_LOCALES",
    )

    #: Whether this game offers the Sandbox (the home folder hidden while it plays).
    supports_secure_mode = False
    sandbox_default_on: bool = True

    #: Whether the recorded version is the download package's, not the build the game shows.
    #: HBR's feed said 4.0.3 while its own title screen said 4.0.2(72) (11-24), so the page
    #: labels it as the download version instead of presenting it as the game's build.
    version_is_download = False

    _creating_prefix: bool = False

    def _storage_problem(self) -> storage.StorageProblem | None:
        direct_fn = getattr(self, "direct_mode", None)
        direct = bool(direct_fn()) if callable(direct_fn) else False
        has_install_dir = direct or bool(profile_setting(self.ctx.profile, "install_dir"))
        install_dir = self.install_dir() if has_install_dir else None
        return storage.check_profile_storage(
            self.ctx.profile,
            install_dir=install_dir,
            prefix=self.prefix(),
            profile_name=self.ctx.name,
            data_dir=self.ctx.data_path(),
        )

    def _require_storage(self) -> None:
        problem = self._storage_problem()
        if problem is not None:
            raise BackendError(problem.message)
        prefixguard.require_usable(self.prefix())

    def _require_download_storage(self) -> None:
        self._require_storage()
        if self.direct_mode():
            problem = fstype.write_problem(self.install_dir())
            if problem:
                raise BackendError(problem)

    def status(self) -> Status:
        prefix = self.prefix()
        direct = self.direct_mode()
        problem = self._storage_problem()
        if problem is not None:
            return storage.missing_status(
                problem,
                {
                    "prefix": str(prefix),
                    "exe": "",
                    "runner": self.runner_id(),
                    "pids": [],
                    "mode": "direct" if direct else "official",
                    "renderer": getattr(self, "_renderer", None) or "",
                },
            )
        target = self.direct_target() if direct else self.find_launcher()
        incomplete = direct and self._install_incomplete()
        pids = scan_pids(self._running_patterns(target))
        elsewhere = not self.game_process_names and self._running_elsewhere()
        running = bool(pids) or elsewhere
        data = {
            "prefix": str(prefix),
            "exe": str(target) if target else "",
            "runner": self.runner_id(),
            "pids": pids,
            "mode": "direct" if direct else "official",
            "can_repair": direct and self.install_dir().is_dir(),
            "can_quick_check": direct and self.install_dir().is_dir(),  # #1951
            "renderer": getattr(self, "_renderer", None) or "",
        }
        if elsewhere:
            data["running_elsewhere"] = True
        steam_managed = direct and self._steam_managed()
        version: str | None = None
        if direct:
            additions, version, early = self._direct_status_parts(target, incomplete)
        else:
            additions, version, early = self._official_status_parts(target)
        data.update(additions)
        if early is not None:
            early.data = data
            return early
        if self._runner_missing():
            return Status(
                state="error",
                version=version,
                running=False,
                message=(
                    "Game files are present but the Proton runner is missing: "
                    "choose or install a runner in Settings."
                ),
                data=data,
            )
        message = ""
        note = graphics.vulkan_note()
        if note:
            message = note
        if steam_managed:  # #1943: Steam updates and repairs it; Nadare only starts it
            data.update(steam_managed=True, can_repair=False, can_update=False)
            data["update_available"] = False
            data.pop("predownload_version", None)
            data.pop("predownload_ready", None)
            message = steamowned.MESSAGE + (f". {message}" if message else "")
        return Status(
            state="running" if running else "installed",
            version=version,
            running=running,
            message=message,
            data=data,
        )

    def _runner_missing(self) -> bool:
        """Whether the profile's explicit runner no longer resolves (status/Verify/Repair).

        A default-family runner is downloaded on first launch, so an unset value is
        never an error here; only an explicit runner that cannot be found is.
        """
        rid = self.runner_id()
        if not rid or rid in runners.RUNNERS:
            return False
        try:
            self.resolve_runner()
        except (BackendError, runners.RunnerError):
            return True
        return False

    def _direct_status_parts(
        self, target: Path | None, incomplete: bool
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        """The version/update fields and not-installed check of a direct install."""
        additions: dict[str, Any] = {}
        version = self._installed_version()
        if version:
            additions["version"] = version
            if self.version_is_download:
                additions["version_kind"] = "download"
        latest = self._read_latest()
        published = str(latest["version"]) if latest else None
        # Purely local: the published version is refreshed by check_update(). Compare with the
        # same +client- rule the download plan uses, or a suffix-only change looks like an update.
        # An older published version is a stale index, never an update (#1960).
        additions["update_available"] = bool(
            version
            and published
            and not versions_equal(version, published)
            and not version_older(published, version)
        )
        if additions["update_available"]:
            additions["latest_version"] = published  # the page names what Update brings
            additions.update(self.published_update_sizes())  # cached; never the network
        if target is None or not target.is_file() or incomplete:
            # Files may already be on disk from a cancelled/failed install, but
            # only a finished sync counts as installed.
            interrupted = self._interrupted_update() if incomplete else None
            if interrupted is not None:
                message = (
                    "Update interrupted. Select RESUME to finish the incomplete update "
                    "to the latest version."
                )
            elif incomplete:
                # Say how much is on disk, so "Cancel" is not mistaken for "deleted" (#991).
                # status() runs off the GUI thread; only an interrupted install walks the tree.
                partial = diskspace.tree_bytes(self.install_dir())
                additions["partial_bytes"] = partial
                message = (
                    f"installation incomplete — {diskspace.human_size(partial)} downloaded so "
                    "far; click RESUME to finish, or remove the game to delete it"
                )
            else:
                message = f"{self.display_name} is not installed yet"
            if incomplete:
                additions["incomplete"] = True
            if interrupted is not None:
                # The game was installed and is part-way through an update: views keep it
                # looking installed (the sidebar does not dim it, #2140).
                additions["update_interrupted"] = True
            return (
                additions,
                version,
                Status(state="not_installed", version=version, message=message),
            )
        return additions, version, None

    def _official_status_parts(
        self, target: Path | None
    ) -> tuple[dict[str, Any], str | None, Status | None]:
        """The not-installed check of an official launcher (no extra fields)."""
        if target is None:
            return (
                {},
                None,
                Status(
                    state="not_installed",
                    message=f"{self.display_name} is not installed yet",
                ),
            )
        return {}, None, None

    def _running_patterns(self, target: Path | None | object = _SEARCH) -> ProcessQuery:
        """Playing tracks the game executable where it is known, never its launcher."""
        if self.game_process_names:
            return ProcessQuery(
                prefix=str(self.prefix()), names=self.game_process_names, require_name=True
            )
        return self._patterns(target)

    def _patterns(self, target: Path | None | object = _SEARCH) -> ProcessQuery:
        """Build the structured process query for this profile's launcher.

        Pass the launcher already resolved (``None`` for "not installed") to skip the search.
        """
        extra = profile_setting(self.ctx.profile, "process_match")
        if target is _SEARCH:
            target = self.find_launcher()
        names = (target.name,) if target is not None else ()
        return ProcessQuery(
            prefix=str(self.prefix()),
            names=names,
            match=str(extra) if extra else "",
        )

    def _ensure_prefix(self) -> bool:
        """Create the prefix; return True when the VC++ step already ran."""
        prefix = self.prefix()
        storage.require_path(prefix, kind="prefix")
        if not self._creating_prefix:
            self._require_storage()
        if (prefix / "drive_c").is_dir():
            return False
        # Only clean up a tree this call creates: an existing prefix (even a
        # half-built one the user pointed us at) is never deleted on failure.
        created = not prefix.exists()
        prefix.mkdir(parents=True, exist_ok=True)
        # wineboot starts what the registry names. A game may have left one here and moved
        # drive_c away, so only an empty prefix is set up outside the Sandbox (#2724).
        used = any(prefix.iterdir())
        self.ctx.emit(Event("step", f"Creating the Wine prefix at {prefix}"))
        try:
            if used:
                code = self._run_in_prefix(["wineboot", "-u"])
            else:
                argv, env = self._prefix_command(["wineboot", "-u"])
                code = stream(argv, env, on_line=self._on_line, cancel=self.ctx.cancel)
                self._wait_for_direct_proton(argv, env)
            if code != 0 or not (prefix / "drive_c").is_dir():
                raise BackendError(
                    self._watch.explain(f"prefix creation failed (exit {code})")
                )
        except BaseException:
            # A cancelled/failed wineboot can leave drive_c behind, which would
            # make the next install treat the broken prefix as complete.
            if created:
                shutil.rmtree(prefix, ignore_errors=True)
            raise
        self._run_vcredist(created=True)
        return True

    def install(self) -> None:
        self.ctx.cancel.raise_if_cancelled()
        self._require_download_storage()
        self._direct_attempt_failed = False
        self._ensure_default_runner(strict=False)
        # Record the prefix the install uses so uninstall may later remove an
        # explicitly configured external prefix (and only that one).
        self.ctx.set(INSTALLED_PREFIX_KEY, str(self.prefix()))
        if self.direct_mode():
            self._creating_prefix = True
            try:
                self._ensure_direct_prefix()
            finally:
                self._creating_prefix = False
            self._sync_direct()
            return
        self.ctx.set("prefix", str(self.prefix()))
        self._creating_prefix = True
        try:
            ran_vc = self._ensure_prefix()
        finally:
            self._creating_prefix = False
        if not ran_vc:
            self._run_vcredist(created=False)
        launcher_before_direct = self._launcher_state()
        if self._install_launcher_directly():
            self.ctx.emit(Event("done", self.install_done_message()))
            return
        url = self.require_installer_url(resolve=True)
        installer = self._download_installer(url)
        direct_failed = (
            self._direct_attempt_failed
            and self._launcher_state() != launcher_before_direct
        )
        # A launcher the failed direct download just wrote is not evidence for the installer.
        planted = self._launcher_state() if direct_failed else None
        had_launcher = False if direct_failed else self.find_launcher() is not None
        code = self._run_installer(installer)
        left_by_failed_attempt = (
            direct_failed and planted is not None and self._launcher_state() == planted
        )
        # A launcher left by an earlier install says nothing about this attempt (#934).
        if (
            self.find_launcher() is None
            or (had_launcher and code != 0)
            or left_by_failed_attempt
        ):
            self.info(f"{self.display_name} installer exited with code {code} and left no launcher")
            if getattr(self, "_installer_sandboxed", False):
                # Inside the Sandbox the home folder is an empty stand-in: an installer that
                # installed into S: or the home wrote into it, and that is gone now.
                raise BackendError(
                    self._watch.explain(
                        f"The {self.display_name} installer left no launcher. It ran in the "
                        "Sandbox, which hides your home folder: if it offered a folder on S: or "
                        "in your home, run Install again and choose a folder on C: (or turn "
                        "Sandbox off for this game)."
                    )
                )
            raise BackendError(
                self._watch.explain(
                    f"The {self.display_name} installer did not finish. Try Install again. "
                    "If it still "
                    "fails, open Settings → Runner and choose Proton-CachyOS."
                )
            )
        self.ctx.emit(Event("done", self.install_done_message()))

    def install_done_message(self) -> str:
        """The last line of a successful launcher install (a subclass may say what is next)."""
        return f"{self.display_name} installer finished"

    def update(self) -> None:
        self.ctx.cancel.raise_if_cancelled()
        self._require_download_storage()
        if self.direct_mode():
            target = self.direct_target()
            if target is None or not target.is_file():
                raise BackendNotInstalled(f"{self.display_name} is not installed")
            self._sync_direct()
            return
        if self.find_launcher() is None:
            raise BackendNotInstalled("the game is not installed")
        self.ctx.emit(
            Event("step", f"Starting the {self.display_name} launcher (it checks for updates)")
        )
        code = self.launch()
        if code != 0:
            raise BackendError(
                self._watch.explain(f"the {self.display_name} launcher exited with code {code}")
            )

    #: Set by :meth:`repair` so ``_sync_direct`` always hashes every file instead of
    #: trusting ``installed-files.json`` (#2281).
    _repairing: bool = False

    def repair(self) -> None:
        if not self.direct_mode():
            raise BackendUnsupported(
                "Repair is only available when Nadare manages the game files"
            )
        self._require_download_storage()
        if not self.install_dir().is_dir() or (
            storage._is_missing_or_empty(self.install_dir())
            and (
                pairedstorage.is_paired(self.ctx.profile)
                or storage._drive_looks_gone(self.install_dir())
            )
        ):
            raise BackendNotInstalled(f"{self.display_name} is not installed")

        if pairedstorage.is_paired(self.ctx.profile) and storage._is_missing_or_empty(
            self.prefix()
        ):
            raise BackendError(
                f"Wine prefix missing: connect the drive for {self.prefix()} before repairing."
            )
        self._repairing = True
        try:
            self._sync_direct()
        finally:
            self._repairing = False
        try:
            missing = self._missing_entries(verify=False)
        except (BackendError, *self._manifest_errors) as exc:
            if isinstance(exc, BackendError):
                raise
            raise self._manifest_error(exc) from exc
        if missing:
            names = ", ".join(entry.path for entry in missing[:5])
            if len(missing) > 5:
                names += f" (+{len(missing) - 5} more)"
            raise BackendError(
                f"{len(missing)} game file(s) are still damaged: {names}. "
                "Try again, or reinstall the game."
            )
        self.ctx.emit(Event("done", "All game files check out"))

    def remake_prefix(self) -> None:
        """Move the corrupted prefix aside and rebuild it, keeping the game files."""
        self._require_storage()
        # The launcher counts here too: it uses the prefix that moves aside.
        if scan_pids(self._patterns()) or self._game_running() or self._running_elsewhere():
            raise BackendError("Stop the game before rebuilding its Wine prefix", 8)
        # Moving another user's prefix aside would put its files back still theirs (#2328).
        prefixguard.require_owned(self.prefix())
        # The rebuild restores only this game's folder, so a game of another profile in the
        # same prefix would be left in the backup (#919).
        self._refuse_if_shared(self.prefix(), "rebuild")
        # Make sure a runner exists BEFORE anything is moved: wineboot needs it.
        self._ensure_default_runner(strict=True)
        self.ctx.emit(Event("step", "Moving the old Wine prefix aside"))
        # Recorded (and saved) before anything moves: a killed rebuild is put back at the next
        # start, and its backup is never mistaken for disposable profile data (#1490).
        backup = prefixmove.begin_rebuild(self.ctx, self.prefix(), [self.install_dir()])
        moved: list[Path] = []
        new_proof = None
        try:
            # _ensure_prefix creates the new prefix and runs wineboot; when it
            # returns False the VC++ step still has to run.
            self._creating_prefix = True
            try:
                ran_vc = self._ensure_prefix()
            finally:
                self._creating_prefix = False
            if not ran_vc:
                self._run_vcredist(created=False)
            # An install_dir outside the prefix is left alone: nothing matches
            # ``relative_to(prefix)`` and restore_inside simply moves nothing.
            moved = prefixmove.restore_inside(backup, self.prefix(), [self.install_dir()])
            if pairedstorage.is_paired(self.ctx.profile):
                new_proof = pairedstorage.stamp_half(self.prefix())
                if new_proof is None:
                    raise BackendError(
                        tr("Could not mark the new Wine prefix. The old prefix was restored.")
                    )
        except BaseException:
            prefixmove.roll_back(backup, self.prefix(), moved)
            prefixmove.end_rebuild(self.ctx, backup, kept=False)
            raise
        # Save the new proof together with clearing the rebuild intent. A crash before
        # this write restores the old prefix and its still-matching proof (#2517).
        with self.ctx.config.locked():
            if new_proof is not None:
                layout = self.ctx.profile[pairedstorage.LAYOUT_KEY]
                layout["halves"][pairedstorage.ROLE_PREFIX]["proof"] = new_proof
            prefixmove.end_rebuild(self.ctx, backup, kept=True)
        self.ctx.emit(
            Event(
                "done",
                f"The Wine prefix was rebuilt. The old one was kept at {backup}; "
                "delete it when you are sure everything works.",
            )
        )

    #: A launch that ends sooner than this with a runtime failure in its output never ran.
    _QUICK_EXIT_SECONDS = 30
    #: Files this game writes when it dies at start, with what to try (#1956, core/fastexit).
    fast_exit_artifacts: tuple[fastexit.Artifact, ...] = ()

    def login(self) -> None:
        raise BackendUnsupported(
            f"{self.display_name} logs in inside the game; there is no separate login step"
        )

    #: ``verify(quick=True)`` compares sizes only (#1951).
    quick_check = True

    def _never_installed(self, target: Path | None) -> bool:
        """No game file and no trace of an install: nothing is damaged, it was never there."""
        return (
            (target is None or not target.is_file())
            and not self._install_incomplete()
            and self._read_version_file() is None
            and not self.ctx.profile.get(storage.INSTALLED_PATHS_KEY)
        )

    def verify(self, quick: bool = False) -> dict[str, Any]:
        """Check the install. ``quick`` compares file sizes only, never contents (#1951)."""
        direct = self.direct_mode()
        target = self.direct_target() if direct else self.find_launcher()
        if direct and self._never_installed(target):
            return {
                "outcome": "not_installed",
                "message": f"{self.display_name} is not installed yet",
                "quick": quick,
            }
        checks = {
            "prefix": (self.prefix() / "drive_c").is_dir(),
            "launcher": target is not None and target.is_file()
            if direct
            else target is not None,
        }
        if self.runner_id():
            # Only an explicit runner can go missing (the default one is fetched at launch).
            checks["runner"] = not self._runner_missing()
        missing: list[Any] = []
        manifest_note = ""
        skipped = ""
        if direct:
            checks["installation"] = not self._install_incomplete()
            if checks["installation"] and checks["launcher"]:
                try:
                    missing = (
                        self._missing_entries(verify=False) if quick else self._missing_entries()
                    )
                except OlderFileList as exc:
                    skipped = exc.check_message
                except (BackendError, *self._manifest_errors) as exc:
                    # Offline or a broken manifest: do not call the files bad.
                    manifest_note = f" (could not compare with the game's file list: {exc})"
                else:
                    checks["files"] = not missing
        failed = [name for name, ok in checks.items() if not ok]
        if not failed and skipped:
            message = skipped
        elif not failed and quick and "files" in checks:
            message = (
                "sizes match: every game file is there at its expected size (a quick check; "
                "Check game files also compares their contents)"
            )
        elif not failed:
            message = "all checks passed" + manifest_note
        elif direct and missing:
            names = ", ".join(entry.path for entry in missing[:5])
            if len(missing) > 5:
                names += f" (+{len(missing) - 5} more)"
            message = (
                f"integrity check failed: {len(missing)} game file(s) missing or changed "
                f"({names}); click INSTALL or UPDATE, or Repair files, to finish"
            )
        elif direct and checks.get("installation") is False:
            message = "integrity check failed: installation incomplete — click RESUME to finish"
        else:
            message = "integrity check failed: " + ", ".join(failed)
        if not checks["prefix"]:
            message += " Rebuild the Wine prefix in Settings."
        report: dict[str, Any] = {
            "message": message,
            "checks": checks,
            "quick": quick,
            "failed": failed,
            "prefix": str(self.prefix()),
            "exe": str(target) if target else "",
        }
        if skipped and not failed:
            report["outcome"] = "nothing_to_verify"
        else:
            report["verified"] = not failed
        return report

    def _refuse_if_shared(self, tree: Path, action: str = "remove") -> None:
        """Never delete or move a tree another profile's install dir or prefix overlaps."""
        from ..core.removal import shared_with

        other = shared_with(self.ctx.config.profiles, self.ctx.name, tree.resolve())
        if other:
            raise BackendError(f"refusing to {action} {tree}: it is shared with profile {other!r}")


__all__ = [
    "KIND",
    "WineGameBackend",
    "_SEARCH_MAX_DEPTH",
    "_SEARCH_MAX_DIRS",
    "INSTALL_MARKER",
    "_UPDATE_LINE",
    "_marker_version",
    "VERSION_FILE",
    "UPDATE_CHECK_INTERVAL",
    "_atomic_write_json",
]
