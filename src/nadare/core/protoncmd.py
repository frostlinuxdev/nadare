# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The parts of a Proton command every Wine-prefix game shares (#1448, #1449).

The launch command used to be built in three places (the WineGame backends, CZN, the generic
``wine`` kind), and fixes landed in one of them only. Each builder still owns what is its own
(the runner, Display, renderer, Environment), but asks this module for:

* :func:`proton_argv`: the one umu decision. Nadare's own pinned umu first, a system umu-run
  only without it (both inside :func:`umu.resolve`); no bare ``proton run`` on a desktop
  (#1338: it skips the Steam Runtime and every per-game fix); Ubuntu's AppArmor block refused
  before the launch; inside the Flatpak's Sandbox, Proton runs directly (umu needs the session
  bus a Sandboxed game must not have).
* :func:`play_speedups`: the FSR4 setup (no manifest download before RDNA4) and the winebus SDL
  skip without a gamepad, each about 2 s of every Play.

``tests/test_launch_parity_1448.py`` checks every kind that runs a prefix goes through both.
"""

from __future__ import annotations

import os
import subprocess
from collections import ChainMap
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import (
    directkinds,
    flatpakgl,
    fsr4,
    graphics,
    mangohud,
    monitors,
    paths,
    process,
    pvlocales,
    runners,
    sandbox,
    shadercache,
    umu,
    umucheck,
    umuprefix,
    userns,
    winebus,
)
from .backends import BackendError
from .config import profile_value
from .events import Cancel, Emitter, Event


def unavailable_message() -> str:
    """Why umu could not be set up, plus Ubuntu's one-time fix when that is ALSO in the way
    (otherwise the AppArmor block surfaced only after the next attempt; stress u3)."""
    message = umu.unavailable_message()
    if userns.blocks_runtime():
        message = userns.with_hint(message, blocked=True)
    return message


def refuse_if_userns_blocked() -> None:
    """Ask for Ubuntu's one-time AppArmor fix BEFORE the launch (#1338)."""
    if userns.blocks_runtime():
        raise BackendError(userns.with_hint(userns.BLOCKED_BEFORE_LAUNCH, blocked=True))


def resolve_umu(
    configured: str = "umu-run",
    *,
    sandboxed: bool = False,
    emit: Emitter | None = None,
    cancel: Cancel | None = None,
) -> str | None:
    """The umu-run to use, or ``None`` when Proton must run directly.

    This is the one umu decision every Proton command shares. A desktop install never
    returns ``None``: no usable umu is an error (#1338). Only inside the Flatpak (its
    Sandbox, or umu unusable there) does Proton run directly.
    """
    flatpak = sandbox.in_flatpak()
    umu_run = None
    if not (flatpak and sandboxed):
        umu_run = umu.resolve(configured, allow_download=True, emit=emit, cancel=cancel)
        if umu_run is None and not flatpak:
            raise BackendError(unavailable_message())
        if umu_run is not None and not flatpak:
            refuse_if_userns_blocked()
    return umu_run


def proton_argv(
    args: list[str],
    *,
    proton: str | Path,
    prefix: Path,
    env: dict[str, str],
    configured: str = "umu-run",
    sandboxed: bool = False,
    emit: Emitter,
    cancel: Cancel | None = None,
) -> list[str]:
    """The argv that runs ``args`` on the Proton runner ``proton``; updates ``env`` in place.

    ``sandboxed`` says the command will run in the Sandbox: inside the Flatpak that means
    ``flatpak-spawn --sandbox``, where umu cannot run, so Proton runs directly.
    """
    umu_run = resolve_umu(configured, sandboxed=sandboxed, emit=emit, cancel=cancel)
    # Inside the Flatpak 32-bit programs always run in WoW64 mode: it ships no 32-bit
    # libraries (#2400).
    flatpakgl.apply_wow64(env)
    if flatpakgl.wow64_needed() and not flatpakgl.runner_supports_wow64(proton):
        emit(
            Event(
                "log",
                "This runner is too old for WoW64 mode, so its 32-bit programs may not start "
                "in the Flatpak. Choose a newer runner in the game's settings.",
            )
        )
    if umu_run:
        owned = False
        if configured in ("", "umu-run") and hasattr(umu, "prepare_runtime"):
            # Nadare's own umu: the runtime goes in its own folder.
            owned = umu.prepare_runtime(str(umu_run), env, emit)
        if not owned:
            # A system or profile-named umu keeps umu's default location.
            umu.note_first_runtime(emit)
        # A sandboxed game can write in the runtime folder: never run what it left (#2094).
        umucheck.refuse_if_changed(env, sandboxed=sandboxed, emit=emit)
        # A dangling drive_c/users link stops umu before the program starts (#2330).
        umuprefix.repair_users(prefix)
        kept = umuprefix.kept_links(prefix)
        if kept:
            # umu stops with FileExistsError on these: name them before it does (#2364).
            emit(Event("step", umu.prefix_hint(kept)))
        # Locales the runtime would compile on every launch, kept once (~2 s a Play).
        env.update(pvlocales.prepare(env, paths.cache_dir()))
        flatpakgl.apply_pressure_vessel_arch(env)
        return umu.run_argv(umu_run, args)
    # Only inside the Flatpak (its Sandbox, or umu unavailable there): run the Proton tree
    # directly with the runtime's pinned libraries.
    argv, env_updates = sandbox.proton_direct(Path(proton), prefix, args)
    env.update(env_updates)
    return argv


def note_prefix_upgrade(
    owner: Any, prefix: Path, proton: str | Path, *, name: str, emit: Emitter
) -> None:
    """Say so when this runner will upgrade the prefix first (#1422): about 40 s of a Play
    that otherwise looks stuck. Once per prefix version change (remembered on ``owner``), not
    per helper command."""
    try:
        pending = runners.prefix_upgrade(prefix, Path(proton))
    except Exception:  # noqa: BLE001 - a notice must never stop a launch
        return
    if pending is None or getattr(owner, "_prefix_upgrade_noted", None) == pending:
        return
    owner._prefix_upgrade_noted = pending
    emit(
        Event(
            "step",
            f"{name}: updating the game's Wine prefix for {pending[1]} "
            "(once per runner version; this can take a minute)",
        )
    )


#: DW-Proton's ws2_32 raises the game's curl timeout only when this is a non-zero number;
#: unset it is off. HoYoProtect can fail to start (c0000355) on a slow network without it (#2243).
TIMEOUT_FIX_ENV = "WINE_ENABLE_TIMEOUT_FIX"


def hoyo_timeout_fix(
    env: dict[str, str],
    *,
    kind: str | None,
    runner: str | Path | None,
    info: Callable[[str], None],
) -> None:
    """Turn on DW-Proton's network timeout fix for HoYo's games; call after the profile's
    Environment, so a value the user set is kept."""
    if kind not in directkinds.HOYO_KINDS or runner is None:
        return
    if runners.runner_family(runner) != "dwproton" or TIMEOUT_FIX_ENV in env:
        return
    env[TIMEOUT_FIX_ENV] = "1"
    info(f"{TIMEOUT_FIX_ENV}=1: DW-Proton's network timeout fix for the anti-cheat (#2243)")


def play_speedups(
    env: dict[str, str], prefix: Path, *, proton: bool, info: Callable[[str], None]
) -> None:
    """The Play-time savings every prefix launch gets; call after the profile's Environment,
    so a value the user set is kept."""
    if proton:
        # DW-Proton's FSR4 upgrade downloads a manifest on every launch; useless before RDNA4.
        env.update(fsr4.upgrade_env(env))
    # Steam Input hints can be filtered out of the child environment when a wrapper
    # drops the Steam launch ID. Consult them here without forwarding them to Wine.
    note = winebus.prepare(prefix, ChainMap(env, os.environ))
    if note:
        info(note)


# ---- the launch environment every Wine/Proton backend builds (#2322 architecture 2) ----


def layer_game_env(
    env: dict[str, str],
    ctx: Any,
    *,
    kind: str,
    runner: str | Path | None,
    info: Callable[[str], None],
    defaults: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> None:
    """The layers every prefix command gets, in one order for WineGame, Wine and CZN.

    Renderer and graphics choices, then the backend's own ``defaults`` (kept when already
    set), monitors, MangoHud, the shader cache, and last the profile's Environment and the
    caller's ``extra_env``, so a value the user set wins over every layer before it. A
    ``WINEDLLOVERRIDES`` value wins one DLL at a time instead: see
    :func:`nadare.core.process.apply_extra_env`. ``kind`` is ``proton`` or ``wine``.
    """
    env.update(graphics.renderer_env(ctx.profile, kind=kind, environ=env))
    graphics.apply_env(env, ctx, report=info)
    for name, value in (defaults or {}).items():
        env.setdefault(name, value)
    monitors.apply_env(env, ctx)
    mangohud.apply_env(env, ctx, report=info)
    shadercache.prepare(
        ctx.name, env, info, runner=Path(runner) if kind == "proton" and runner else None
    )
    profile_env = profile_value(ctx.profile, "extra_env")
    process.apply_extra_env(
        env,
        profile_env if isinstance(profile_env, dict) else None,
        reserved=process.LAUNCH_RESERVED_ENV,
    )
    process.apply_extra_env(env, extra_env, reserved=process.LAUNCH_RESERVED_ENV)


def finish_game_env(
    env: dict[str, str],
    ctx: Any,
    prefix: Path,
    *,
    kind: str,
    runner: str | Path | None,
    backend_kind: str | None,
    sandboxed: bool,
    info: Callable[[str], None],
    log_line: Callable[[str], None] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The last steps, after the profile's Environment: Play speed-ups, the HoYo timeout fix,
    the shader-cache log lines, and the sanitised environment the command runs with."""
    play_speedups(env, prefix, proton=kind == "proton", info=info)
    if kind == "proton":
        hoyo_timeout_fix(env, kind=backend_kind, runner=runner, info=info)
    (log_line or info)(graphics.implicit_layer_summary(env))
    shadercache.log_caches(ctx.name, prefix, env, log_line or info, sandboxed=sandboxed)
    return process.sanitize_game_env(
        env, preserve=process.launchenv.explicit_names(ctx.profile, extra_env)
    )


_DIRECT_VERBS = ("run", "waitforexitandrun")


def is_direct_proton(argv: list[str]) -> bool:
    """True for the direct ``<runner>/proton run`` (or a game's ``waitforexitandrun``, #2380)
    command used when umu-run is not."""
    return len(argv) >= 2 and Path(argv[0]).name == "proton" and argv[1] in _DIRECT_VERBS


def as_game(argv: list[str], env: dict[str, str]) -> list[str]:
    """The game's own command: a direct ``proton run`` becomes ``waitforexitandrun`` (#2380).

    protonfixes runs only for that verb, and picks the game's fix by ``UMU_ID``, which umu
    sets from ``GAMEID``; the direct path (the Flatpak's Sandbox) sets it here. Helpers keep
    ``run``: the other verb first waits for every Wine process in the prefix. A fix that
    needs winetricks may still fail under WoW64 (winetricks unsets WINEARCH); protonfixes
    logs that and the game starts anyway. Every other command comes back unchanged.

    Use umu's default for missing IDs (#2472) so protonfixes can match the executable
    without trying to extract a Steam app ID from a prefix folder name.
    """
    if len(argv) < 2 or Path(argv[0]).name != "proton" or argv[1] != "run":
        return argv
    game_id = (env.get("UMU_ID") or "").strip() or (env.get("GAMEID") or "").strip()
    env["UMU_ID"] = game_id or "umu-default"
    return [argv[0], "waitforexitandrun", *argv[2:]]


def as_helper(argv: list[str]) -> list[str]:
    """``argv`` with a game's ``waitforexitandrun`` put back to ``run`` (Stop's taskkill).

    The verb is found wherever Proton sits (behind MangoHud or the Sandbox's Wine wait):
    with it, taskkill would first wait for the very game it is asked to close."""
    out = list(argv)
    for at in range(len(out) - 1):
        if Path(out[at]).name == "proton" and out[at + 1] == "waitforexitandrun":
            out[at + 1] = "run"
            break
    return out


def wait_for_direct_proton(
    argv: list[str], env: Mapping[str, str], info: Callable[[str], None]
) -> None:
    """Wait for Wine to finish; ``proton run`` returns before wineboot does.

    umu-run waits by itself, but the direct Proton path (Flatpak Sandbox) does not: without
    this the next install step saw Wine's own processes in the prefix and refused with "Stop
    the game before installing".
    """
    if not is_direct_proton(argv):
        return
    proton = env.get("PROTONPATH")
    data = env.get("STEAM_COMPAT_DATA_PATH")
    if not proton or not data:
        return
    wineserver = Path(proton) / "files" / "bin" / "wineserver"
    if not wineserver.is_file():
        info(f"wineserver not found at {wineserver}; not waiting for Wine to finish")
        return
    wait_env = dict(env)
    # Proton keeps the Wine prefix in <STEAM_COMPAT_DATA_PATH>/pfx.
    wait_env["WINEPREFIX"] = str(Path(data) / "pfx")
    try:
        subprocess.run(  # noqa: S603 - the runner's own wineserver, fixed argv
            [str(wineserver), "-w"],
            env=wait_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        info("Wine did not finish within 120 s; carrying on")
    except OSError as exc:
        info(f"could not wait for Wine to finish ({exc}); carrying on")
