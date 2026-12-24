# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Sandbox support shared by the Wine backends: wrap a launch with the home hidden.

The backend supplies where its prefix and game folder are; this mixin decides whether the
Sandbox is wanted, checks that bubblewrap can run here, and builds the wrapped command.
"""

from __future__ import annotations

import logging
import os
import tempfile
import urllib.parse
from collections.abc import Iterable
from pathlib import Path

from . import (
    gamesandbox,
    hostlibs,
    linkrelay,
    mangohud,
    paths,
    protoncmd,
    sandbox,
    sandboxpaths,
    steamrtbox,
    umucheck,
    umuplatform,
)
from .backends import BackendError, Option
from .config import as_bool, profile_value

log = logging.getLogger(__name__)

#: Last-resort per-game exemptions from the Sandbox's private /tmp and PID namespace.
#: Kept out of Settings (config-only): a wrong value gives back isolation the Sandbox
#: exists for, and only a broken game needs it.
SANDBOX_EXEMPTION_OPTIONS = (
    Option(
        "sandbox_share_pid",
        "Share the game's process list with this computer",
        "bool",
        "Turns off the game's private process list (PID namespace). Only for a game "
        "that cannot start without seeing this computer's processes. Config file only.",
        default=False,
        advanced=True,
    ),
    Option(
        "sandbox_host_tmp",
        "Let the game use this computer's temporary folder",
        "bool",
        "Turns off the game's private temporary folder (/tmp). Only for a game that "
        "needs a file Nadare cannot put there. Config file only.",
        default=False,
        advanced=True,
    ),
    # The game's own Sandbox path tables (#1955): lists, checked at launch (sandboxpaths).
    Option(
        "sandbox_read_only",
        "Extra folders the game may read",
        "text",
        "A list of absolute paths shown to the game read only. Config file only; see "
        "docs/SECURE-MODE.md.",
        advanced=True,
    ),
    Option(
        "sandbox_bind",
        "Extra folders the game may read and write",
        "text",
        "A list of absolute paths the game may read and write. Config file only; see "
        "docs/SECURE-MODE.md.",
        advanced=True,
    ),
    Option(
        "sandbox_symlinks",
        "Links made inside the Sandbox",
        "text",
        'A list of {"link": ..., "target": ...} links made inside the game\'s Sandbox. '
        "Config file only; see docs/SECURE-MODE.md.",
        advanced=True,
    ),
    Option(
        "sandbox_tmpfs",
        "Extra private folders",
        "text",
        "A list of absolute paths given to the game as empty, private, in-memory folders. "
        "Config file only; see docs/SECURE-MODE.md.",
        advanced=True,
    ),
)


def _broad_message(exc: Exception, *, subject: str = "game", forced: bool = False) -> str:
    """A too-broad game folder stops the launch, on by default or switched on (2026-11-11).

    It used to run the game unprotected with only a log line when the Sandbox was on by default.
    ``forced``: a patcher runs sandboxed whatever the game's switch says (#2054), so turning it
    off is no way out there (b29 final review).
    """
    if forced:
        return (
            f"Sandbox cannot hide your home folder from the {subject}: {exc}. Move the game "
            "into a library (⋯ → Move to another folder…), then try again."
        )
    return (
        f"Sandbox cannot hide your home folder from this game: {exc}. Move the game into a "
        "library (⋯ → Move to another folder…), or turn Sandbox off for this game on its page."
    )


def _umu_launcher_end(argv: list[str]) -> int | None:
    """The index of the argument that starts umu, when ``argv`` launches umu, else ``None``.

    Only the launcher position counts: ``umu-run ...``, or Nadare's own hidden wrapper
    (``nadare --umu-run ...`` frozen, ``python -m nadare --umu-run ...`` from source). A game
    argument that happens to say ``umu-run`` must not run the game outside the Sandbox.
    """
    if not argv:
        return None
    if Path(argv[0]).name == "umu-run":
        return 0
    for lead in (1, 3):
        if argv[lead : lead + 1] == ["--umu-run"] and (lead == 1 or argv[1:3] == ["-m", "nadare"]):
            return lead
    return None


class SandboxMixin:
    """The Sandbox methods, for backends that can run a game under bubblewrap."""

    _link_relay: linkrelay.LinkRelay | None = None
    _sandbox_scratch: gamesandbox.SandboxScratch | None = None
    #: Tells the Steam Runtime check that this run may still change the runtime (#2719).
    _runtime_run: umuplatform.SandboxedRun | None = None

    #: Whether the last :meth:`_secure_wrap` really put its command in the Sandbox;
    #: ``None`` before the first call. The Sandbox can be on and still be skipped (no
    #: bubblewrap here), and Stop must then treat the game as the unsandboxed one it is.
    _sandbox_wrapped: bool | None = None

    #: The command and environment as they run inside the last bubblewrap Sandbox, so Stop
    #: can run its ``taskkill`` there (#1766); ``None`` when there is none to join.
    _sandbox_inside: tuple[list[str], dict[str, str]] | None = None

    def _sandbox_prefix(self) -> Path:
        """The Wine prefix the Sandbox binds writable."""
        raise NotImplementedError

    def _sandbox_game_dir(self) -> Path | None:
        """The game folder the Sandbox binds writable, or ``None``."""
        raise NotImplementedError

    def _steam_runtime_tree(self, argv: list[str], thing: str) -> steamrtbox.Tree | None:
        """A prepared Steam Runtime tree for a direct Proton launch, when opted in (#2395).

        Only a plain ``proton`` command: a wrapper in front (MangoHud) is a Flatpak program the
        tree's /usr does not have. Any failure says so in one line and plays as before.
        """
        config = getattr(getattr(self, "ctx", None), "config", None)
        if not steamrtbox.wanted(getattr(config, "data", None)):
            return None
        if not protoncmd.is_direct_proton(argv):
            return None
        spawn = gamesandbox._flatpak_spawn() or "flatpak-spawn"
        ctx = getattr(self, "ctx", None)
        runtime = steamrtbox.runtime_dir() or steamrtbox.fetch_runtime(
            emit=getattr(ctx, "emit", None), cancel=getattr(ctx, "cancel", None)
        )
        tree, why = steamrtbox.ready(runtime, spawn=spawn)
        if tree is None:
            log.warning("Sandbox: Steam Runtime not used: %s", why)
            self.info(
                f"Sandbox: the Steam Runtime could not be used ({why}); {thing} runs without it."
            )
            return None
        log.info("Sandbox: %s runs in the Steam Runtime tree %s", thing, tree.root)
        return tree

    def secure_mode_enabled(self) -> bool:
        return gamesandbox.wanted(
            self.ctx.profile,
            supported=self.supports_secure_mode,
            default=self.sandbox_default_on,
            required=bool(getattr(self, "sandbox_required", False)),
        )

    def _sandbox_insisted(self) -> bool:
        """Switched on by the player, or required by the game: no unprotected fallback."""
        return gamesandbox.choice(self.ctx.profile) is True or bool(
            getattr(self, "sandbox_required", False)
        )

    def _sandbox_exemptions(self) -> dict[str, bool]:
        """The per-game opt-outs from the private /tmp and PID namespace (all off)."""
        profile = self.ctx.profile
        return {
            "share_pid": bool(as_bool(profile_value(profile, "sandbox_share_pid"), False)),
            "host_tmp": bool(as_bool(profile_value(profile, "sandbox_host_tmp"), False)),
        }

    def _sandbox_check(self, subject: str) -> gamesandbox.Located:
        """The bubblewrap the Sandbox will use here, or why there is none.

        Only the "can it run here" part: an explicit Sandbox on raises instead of falling
        back. A missing bubblewrap is still returned (``binary`` is ``None``) so the caller
        can say why the ``subject`` runs without it when the Sandbox is only on by default.
        """
        explicit = self._sandbox_insisted()
        located = gamesandbox.locate()
        if located.binary is None and explicit:
            if not located.found:
                command = gamesandbox.install_hint(hostlibs.distro_family())
                raise BackendError(
                    "Sandbox needs bubblewrap and Nadare could not find a copy. It comes "
                    "with the game runtime Nadare downloads the first time a game runs; or "
                    f"install it with: {command}. Turn Sandbox off to play without it."
                )
            if located.untrusted:
                raise BackendError(
                    "Sandbox did not start: the game runtime was updated and Nadare has not "
                    "been told to trust its new bubblewrap yet. Restart Nadare and answer "
                    '"Trust the new copy", or turn Sandbox off to play without it.'
                )
            raise BackendError(
                f"Sandbox cannot start here ({located.why}). On Ubuntu 24.04 and newer the "
                "system blocks it; `nadare doctor` shows the fix and docs/SECURE-MODE.md "
                "explains it. Turn Sandbox off to play without it."
            )
        return located

    _overlay_temp = None

    def _overlay_files(self, env):
        """Stage individual private copies for both read-only sandbox transports."""
        updated = dict(env)
        files = []
        for enabled, variable, relative in (
            ("MANGOHUD", "MANGOHUD_CONFIGFILE", "MangoHud/MangoHud.conf"),
            ("ENABLE_VKBASALT", "VKBASALT_CONFIG_FILE", "vkBasalt/vkBasalt.conf"),
        ):
            if updated.get(enabled) != "1":
                continue
            requested = updated.pop(variable, "")
            if enabled == "MANGOHUD" and updated.get("MANGOHUD_CONFIG"):
                continue
            snapshot = mangohud.overlay_snapshot(relative, requested)
            if snapshot:
                source, contents = snapshot
                try:
                    if self._overlay_temp is None:
                        cache = paths.cache_dir()
                        cache.mkdir(parents=True, exist_ok=True)
                        self._overlay_temp = tempfile.TemporaryDirectory(dir=cache)
                    staged = Path(self._overlay_temp.name) / source.name
                    staged.write_bytes(contents)
                    staged.chmod(0o400)
                except OSError:
                    self.info(f"Sandbox: could not copy {source.name}")
                else:
                    files.append(staged)
                    updated[variable] = str(staged)
                    self.info(f"Sandbox: sharing a read-only copy of {source}")
                    continue
            if enabled == "MANGOHUD":
                preset = mangohud.choice(self.ctx.profile)
                if preset in mangohud.PRESETS:
                    updated["MANGOHUD_CONFIG"] = mangohud.PRESETS[preset]
                    self.info("Sandbox: using the MangoHud preset")
        return updated, files

    def _secure_wrap(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        subject: str = "game",
        read_only: Iterable[Path] = (),
        links: bool = True,
        force: bool = False,
        network: bool = True,
    ) -> tuple[list[str], dict[str, str]]:
        """Run the program inside bubblewrap with the home hidden, when the Sandbox is on.

        Play, and a publisher's installer (``subject="installer"``), go through here; prefix
        setup and runtime installers stay unwrapped. ``read_only`` files (the installer Nadare
        downloaded) are bound back so the program can run them; ``links=False`` skips the link
        relay for a program that opens no browser. An explicit Sandbox on means a missing
        bubblewrap or Flatpak is an error, not a fallback; on only by default, the program
        still starts and says why it is not sandboxed. ``force`` wraps it whatever the game's
        switch says (a third-party patcher, #2054), falling back as when on by default unless
        the player switched the Sandbox on; ``network`` False cuts its network.
        """
        self._sandbox_inside = None
        if not force and not self.secure_mode_enabled():
            self._sandbox_wrapped = False
            return argv, env
        if not env.get(gamesandbox.GAME_DRIVE_ENV):
            # Proton's drive S: as the game sees it without the Sandbox, asked on the host:
            # inside, umu would map the bound game folder itself (NTE: "root directory", #1614).
            drive = gamesandbox.game_drive(argv, env)
            if drive is not None:
                env = {**env, gamesandbox.GAME_DRIVE_ENV: drive}
        explicit = self._sandbox_insisted()
        thing = "this game" if subject == "game" else f"the {subject}"
        # A patcher is sandboxed whatever the game's switch says (#2054): no "on by default".
        lead = "Sandbox is on by default" if subject == "game" else f"Nadare runs {thing} sandboxed"
        hide = ", or turn Sandbox off to hide this note." if subject == "game" else "."
        if sandbox.in_flatpak():
            if gamesandbox._flatpak_spawn() is None:
                if explicit:
                    raise BackendError(
                        "Sandbox needs flatpak-spawn, which Nadare could not find in this "
                        "Flatpak. Turn Sandbox off to play without it."
                    )
                self.info(
                    f"{lead} but needs flatpak-spawn, which Nadare could "
                    f"not find; {thing} runs without it.",
                    sandbox=False,
                )
                self._sandbox_wrapped = False
                return argv, env
            env_dir = os.environ.get("XDG_RUNTIME_DIR")
            if not env_dir or not Path(env_dir).is_dir():
                env_dir = tempfile.gettempdir()
            # The relay's pipe must sit outside XDG_RUNTIME_DIR, which Flatpak does not expose
            # to the game; Nadare's cache folder is in the app's own data area.
            pipe = None
            if links:
                cache = paths.cache_dir()
                try:
                    cache.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                pipe = self._start_link_relay(cache)
            tree = None
            try:
                tree = self._steam_runtime_tree(argv, thing)
                if subject == "game":
                    env, overlays = self._overlay_files(env)
                    read_only = (*read_only, *overlays)
                wrapped = gamesandbox.wrap_flatpak(
                    argv,
                    env,
                    prefix=self._sandbox_prefix(),
                    install_dir=self._sandbox_game_dir(),
                    runner_dir=Path(env["PROTONPATH"]) if env.get("PROTONPATH") else None,
                    read_only=read_only,
                    env_dir=env_dir,
                    link_pipe=pipe,
                    network=network,
                    user_paths=sandboxpaths.read(self.ctx.profile),
                    on_refused=self.info,
                    steam_runtime=tree,
                )
            except gamesandbox.BroadBindError as exc:
                if tree is not None:
                    tree.release()
                if links:
                    self._stop_link_relay()
                # On by default or switched on: never run unsandboxed just because the game's
                # folder is too broad (it used to play unprotected with a log line).
                # The user decides: move the game, or turn the Sandbox off for it.
                raise BackendError(_broad_message(exc, subject=subject, forced=force)) from exc
            except BaseException:
                if tree is not None:
                    tree.release()
                if links:
                    self._stop_link_relay()
                raise
            if tree is not None:
                tree.release_later()
            self.info(f"Sandbox: your home folder is hidden from {thing}.", sandbox=True)
            self._sandbox_wrapped = True
            return wrapped
        self._runtime_before_sandbox(argv, env)
        located = self._sandbox_check(subject)
        if located.binary is None:
            if not located.found:
                command = gamesandbox.install_hint(hostlibs.distro_family())
                self.info(
                    f"{lead} but needs bubblewrap, which Nadare could not "
                    f"find; {thing} runs without it. Install it with: {command}{hide}",
                    sandbox=False,
                )
                self._sandbox_wrapped = False
                return argv, env
            if located.untrusted:
                self.info(
                    f"{lead}, but the game runtime was updated and Nadare has "
                    f"not been told to trust its new bubblewrap yet; {thing} runs without the "
                    'Sandbox. Restart Nadare and answer "Trust the new copy".',
                    sandbox=False,
                )
                self._sandbox_wrapped = False
                return argv, env
            self.info(
                f"{lead} but cannot start here ({located.why}); {thing} "
                "runs without it. `nadare doctor` shows the fix.",
                sandbox=False,
            )
            self._sandbox_wrapped = False
            return argv, env
        self._cleanup_sandbox()
        pipe = self._start_link_relay() if links else None
        try:
            prefix = self._sandbox_prefix()
            install_dir = self._sandbox_game_dir()
            runner_dir = Path(env["PROTONPATH"]) if env.get("PROTONPATH") else None
            scratch = gamesandbox.SandboxScratch.create(
                prefix=prefix,
                install_dir=install_dir,
                bound_paths=(runner_dir, *read_only),
            )
            self._sandbox_scratch = scratch
            self._runtime_run = umucheck.sandboxed_run(env)
            if subject == "game":
                env, overlays = self._overlay_files(env)
                read_only = (*read_only, *overlays)
            wrapped = gamesandbox.wrap(
                argv,
                env,
                prefix=prefix,
                install_dir=install_dir,
                runner_dir=runner_dir,
                link_pipe=pipe,
                read_only=read_only,
                bwrap=located.binary,
                network=network,
                scratch_home=scratch.home_dir,
                scratch_mounts=scratch.mount_dirs,
                user_paths=sandboxpaths.read(self.ctx.profile),
                on_refused=self.info,
                **self._sandbox_exemptions(),
            )
        except gamesandbox.BroadBindError as exc:
            self._cleanup_sandbox()
            raise BackendError(_broad_message(exc, subject=subject, forced=force)) from exc
        except BaseException:
            # Any other failure (a path loop, an OSError from a Path, ...) must not leave
            # the relay's thread, FIFO, temp dir or scratch dirs behind for the life of the process.
            self._cleanup_sandbox()
            raise
        self.info(f"Sandbox: your home folder is hidden from {thing}.", sandbox=True)
        self._sandbox_wrapped = True
        self._sandbox_inside = _inside_command(argv, wrapped)
        return wrapped

    def _run_unwrapped(self, argv: list[str], env: dict[str, str], *, on_line) -> int:  # noqa: ANN001
        """Run a setup step outside the Sandbox and return its exit code (backends supply it)."""
        raise NotImplementedError

    def _runtime_before_sandbox(self, argv: list[str], env: dict[str, str]) -> None:
        """Let umu set up its Steam Runtime before the Sandbox looks for the runtime's bubblewrap.

        A first launch through umu had no runtime yet, so the Sandbox found no copy to use
        (Ubuntu VM, 2026-11-14). ``umu-run ""`` downloads the runtime and creates the prefix
        and runs no game code; it runs outside the Sandbox like the rest of prefix setup.
        """
        if argv and Path(argv[0]).name == "mangohud":
            argv = argv[1:]  # CZN's optional overlay goes in front of umu-run (#1556)
            if argv[:1] == ["--dlsym"]:
                argv = argv[1:]
        marker = _umu_launcher_end(argv)
        if marker is None:
            return
        from . import umu

        proton_path = env.get("PROTONPATH")
        variant = umu.required_runtime_folder(proton_path)
        if variant is not None:
            if umu.runtime_variant_downloaded(variant, env.get("UMU_FOLDERS_PATH")):
                return
        elif umu.runtime_downloaded():
            if proton_path:
                log.info(
                    "Sandbox: cannot determine which Steam Runtime %s needs; assuming an existing "
                    "runtime is enough",
                    proton_path,
                )
            return
        from .events import mask

        self.info("Setting up the Steam Runtime and the prefix before the Sandbox starts.")
        try:
            # Line up to the umu program, then an empty game argument: setup only.
            code = self._run_unwrapped(
                [*argv[: marker + 1], ""],
                dict(env),
                on_line=lambda line: self.info(mask(line)),
            )
        except NotImplementedError:
            return
        if code != 0:
            self.info(f"umu's runtime setup ended with exit code {code}.")

    def _start_link_relay(self, directory: Path | None = None) -> Path | None:
        """Start the relay that lets the game open web links; its pipe, or ``None`` on failure.

        Links the game opens (a "Sign in with Google" button) reach the browser through Nadare,
        because the session bus the game would use is hidden too.
        """
        self._stop_link_relay()
        relay = linkrelay.LinkRelay(directory, on_open=self._note_link)
        self._link_relay = relay
        try:
            return relay.start()
        except OSError as exc:
            relay.stop()
            self._link_relay = None
            self.info(f"Sandbox: links in the game cannot open your browser ({exc}).")
            return None
        except BaseException:
            relay.stop()
            self._link_relay = None
            raise

    def _note_link(self, url: str) -> None:
        host = urllib.parse.urlsplit(url).hostname or "a site"
        self.info(f"Sandbox: the game opened a link to {host} in your browser.")

    def _cleanup_sandbox_scratch(self) -> None:
        """Delete this run's disk-backed Sandbox scratch directories (#2045)."""
        if self._overlay_temp is not None:
            self._overlay_temp.cleanup()
            self._overlay_temp = None
        run, self._runtime_run = self._runtime_run, None
        if run is not None:
            run.end()
        scratch, self._sandbox_scratch = self._sandbox_scratch, None
        if scratch is not None:
            scratch.cleanup()

    def _cleanup_sandbox(self) -> None:
        """Tear down per-run Sandbox resources (link relay and disk-backed scratch, #2045)."""
        self._stop_link_relay()
        self._cleanup_sandbox_scratch()

    def _wrap_prefix_run(
        self,
        cmd: list[str],
        env: dict[str, str],
        argv: Iterable[str],
        *,
        subject: str = "prefix tool",
    ) -> tuple[list[str], dict[str, str]]:
        """Wrap a prefix helper command in the Sandbox with its input files read-only (#2318)."""
        return self._secure_wrap(
            cmd,
            env,
            subject=subject,
            read_only=prefix_read_only_paths(argv),
            links=False,
        )

    def _stop_link_relay(self) -> None:
        relay, self._link_relay = self._link_relay, None
        if relay is not None:
            relay.stop()
        self._cleanup_sandbox_scratch()


def prefix_read_only_paths(argv: Iterable[str]) -> tuple[Path, ...]:
    """Existing host files named in ``argv`` (POSIX or ``Z:\\``) to bind read-only (#2318)."""
    found: list[Path] = []
    seen: set[Path] = set()
    for raw in argv:
        text = str(raw)
        if text.startswith(("Z:\\", "z:\\", "Z:/", "z:/")):
            candidate = Path(text[2:].replace("\\", "/"))
        elif text.startswith("/"):
            candidate = Path(text)
        else:
            continue
        if candidate in seen:
            continue
        try:
            if candidate.is_file():
                seen.add(candidate)
                found.append(candidate)
        except OSError:
            continue
    return tuple(found)


def _inside_command(
    argv: list[str], wrapped: tuple[list[str], dict[str, str]]
) -> tuple[list[str], dict[str, str]] | None:
    """``argv`` and the environment it sees inside bubblewrap's ``wrapped`` command.

    That is bubblewrap's environment plus the loader variables it passes with ``--setenv``.
    """
    outer, env = wrapped
    if len(outer) <= len(argv) or outer[-len(argv) - 1 :] != ["--", *argv]:
        return None
    inside = dict(env)
    flags = outer[: -len(argv) - 1]
    for i, part in enumerate(flags[:-2]):
        if part == "--setenv":
            inside[flags[i + 1]] = flags[i + 2]
    return list(argv), inside
