# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Run, query and forget a third-party patch tool for a game backend.

The glue between a backend and :mod:`nadare.core.externalpatch`, with the plain-language
errors the game page and the CLI show. Consent is required on every run.
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import externalpatch, patches, patchspecs, paths
from .backends import BackendError
from .diskspace import human_size
from .events import Cancelled, Event

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .backends import GameBackend

#: How long a headless tool may run before Nadare stops it (torikushiii's install takes about
#: 11 s, its status 5 s; with no display it hangs instead of failing).
HEADLESS_TIMEOUT = 600.0


def offered(backend: GameBackend) -> tuple[externalpatch.ExternalTool, ...]:
    """The third-party tools this game offers (empty for nearly every game)."""
    if not callable(getattr(backend, "install_dir", None)):
        return ()
    return externalpatch.tools_for(str(getattr(backend, "kind", "") or ""))


def _tool(backend: GameBackend, tool_id: str) -> externalpatch.ExternalTool:
    for tool in offered(backend):
        if tool.id == tool_id:
            return tool
    raise BackendError(f"this game has no tool called {tool_id!r}")


def _root(backend: GameBackend) -> Path:
    root = Path(backend.install_dir())  # type: ignore[attr-defined]
    if not root.is_dir():
        raise BackendError("the game is not installed")
    return root.resolve()


def status(backend: GameBackend, tool_id: str) -> str:
    """``none``, ``applied``, ``partial`` or ``undone`` (the originals are back)."""
    tool = _tool(backend, tool_id)
    root = _root(backend)
    return externalpatch.state(root, externalpatch.load_record(root, tool.id))


def status_line(backend: GameBackend, tool: externalpatch.ExternalTool) -> str:
    record = externalpatch.load_record(_root(backend), tool.id)
    state = externalpatch.state(_root(backend), record)
    line = f"{tool.id} {state}"
    if record is not None:
        line += f" ({tool.short} {record.tag})"
    if state == "partial" and tool.partial_hint:
        line += f": {tool.partial_hint}"
    return line


def _takes_on_start(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "on_start" or p.kind is p.VAR_KEYWORD for p in params)


def _in_prefix(
    backend: Any,
    root: Path,
    on_start: Callable[[], None] | None = None,
    *,
    sandbox: bool = False,
    read_only: tuple[Path, ...] = (),
) -> Callable[[list[str]], int]:
    """Run in the game's prefix; ``on_start`` fires once the command is ready to start.

    The command can first copy the Steam Runtime with its own step line; ``on_start``
    comes after it, so the page says the tool's window is open rather than the copy (rc3).
    ``sandbox``: in the Sandbox with no network (a headless patcher, #2054).
    """

    def run(args: list[str]) -> int:
        if sandbox:
            return int(backend.run_in_prefix(args, root, sandbox=True, read_only=read_only))
        if on_start is not None:
            if _takes_on_start(backend.run_in_prefix):
                return int(backend.run_in_prefix(args, root, on_start=on_start))
            on_start()
        return int(backend.run_in_prefix(args, root))

    return run


def open_step(tool: externalpatch.ExternalTool) -> str:
    """The page's line while the tool's own window is open."""
    return (
        f"{tool.short} is open in its own window. Choose your language and apply it, then "
        f"close {tool.short} to come back to Nadare."
    )


def undo_step(tool: externalpatch.ExternalTool, then: externalpatch.ExternalTool) -> str:
    """The page's line while the tool's window is open only to undo it, before ``then``."""
    return (
        f"{tool.short} is open in its own window. Choose Restore Japanese, then close "
        f"{tool.short}. Nadare then puts in the English from {then.short}."
    )


def _still_in(tool: externalpatch.ExternalTool, then: externalpatch.ExternalTool) -> str:
    return (
        f"{tool.short}'s translation is still in the game, so the English from {then.short} "
        f"was not put in. Press the button again and choose Restore Japanese in "
        f"{tool.short}'s window."
    )
def _unix_to_wine(path: Path) -> str:
    """The Z: drive path Wine gives a Linux path."""
    return "Z:" + str(path).replace("/", "\\")


def _timed(
    backend: Any, root: Path, tool: externalpatch.ExternalTool, exe: Path
) -> Callable[[list[str]], int]:
    """Run in the prefix, in the Sandbox with no network, stopping the tool after
    :data:`HEADLESS_TIMEOUT` seconds."""
    base = _in_prefix(backend, root, sandbox=True, read_only=(exe,))
    cancel = getattr(getattr(backend, "ctx", None), "cancel", None)
    if cancel is None or not callable(getattr(cancel, "cancel", None)):
        return base

    def run(args: list[str]) -> int:
        fired = threading.Event()

        def stop() -> None:
            fired.set()
            cancel.cancel()

        timer = threading.Timer(HEADLESS_TIMEOUT, stop)
        timer.daemon = True
        timer.start()
        try:
            return base(args)
        except Cancelled:
            if fired.is_set():
                minutes = max(1, round(HEADLESS_TIMEOUT / 60))
                raise externalpatch.ExternalToolError(
                    f"{tool.short} did not finish within {minutes} minutes and was stopped"
                ) from None
            raise
        finally:
            timer.cancel()

    return run


def _windows_path(rel: str) -> str:
    return "C:\\" + rel.removeprefix("drive_c/").replace("/", "\\")


def _link_into_prefix(backend: Any, tool: externalpatch.ExternalTool, root: Path) -> None:
    """Put the game where the tool looks for it in the prefix (it refuses other drives).

    The default install already lives there. A game installed elsewhere gets a link; a link
    left from an older folder is replaced; a real folder in the way is never touched.
    """
    prefix_fn = getattr(backend, "prefix", None)
    if not tool.prefix_path or not callable(prefix_fn):
        return
    link = Path(prefix_fn()) / tool.prefix_path
    if link.is_symlink():
        if link.resolve() == root:
            return
        link.unlink()
    elif link.exists():
        if link.resolve() == root:
            return
        raise BackendError(
            f"{_windows_path(tool.prefix_path)} in this game's Wine prefix already holds another "
            f"folder, and {tool.short} only looks for the game there. Move that folder away first."
        )
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(root, target_is_directory=True)


ReleaseFn = Callable[[externalpatch.ExternalTool], externalpatch.Release]


def _record_tag(root: Path, tool: externalpatch.ExternalTool) -> tuple[str, ...]:
    record = externalpatch.load_record(root, tool.id)
    return (record.tag,) if record is not None else ()


def _need_display(tool: externalpatch.ExternalTool) -> None:
    if not os.environ.get("DISPLAY"):
        raise BackendError(
            f"{tool.short} needs a desktop session to run (DISPLAY is not set); run it from "
            "Nadare's window or a terminal on the desktop"
        )


def _ready(backend: GameBackend, tool: externalpatch.ExternalTool) -> None:
    """Before a tool touches anything: the game is not running and its runner is set up.

    b29 final review: the CLI ran a patcher into a running game's prefix, and a runner that
    could not be set up failed only after the old KiboTL patch was already out.
    """
    running = getattr(backend, "_game_running", None)
    if callable(running) and running():
        raise BackendError(f"Stop the game before running {tool.short}", 8)
    prepare = getattr(backend, "prepare_prefix", None)
    if callable(prepare):
        prepare()


def _fetch(
    backend: Any,
    tool: externalpatch.ExternalTool,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
    *,
    reuse: externalpatch.ExternalRecord | None = None,
    keep: tuple[str, ...] = (),
) -> tuple[str, Path, str]:
    """``(tag, exe, sha256)``: the exe that made ``reuse`` when still cached, else the latest."""
    if reuse is not None and externalpatch._TAG_RE.fullmatch(reuse.tag):
        cached = paths.cache_dir() / "external" / tool.id / reuse.tag / tool.exe_asset
        try:
            if (
                not cached.is_symlink()
                and cached.is_file()
                and externalpatch.sha256_file(cached) == reuse.exe_sha256
            ):
                return reuse.tag, cached, reuse.exe_sha256
        except OSError:
            pass
    ctx = getattr(backend, "ctx", None)
    keep = (*keep, reuse.tag) if reuse is not None else keep
    tag, exe, _offline = _get_exe(
        backend,
        tool,
        fetch_release or externalpatch.fetch_release,
        fetch_exe or externalpatch.fetch_exe,
        getattr(ctx, "emit", None),
        ctx,
        keep=keep,
    )
    return tag, exe, externalpatch.sha256_file(exe)


def _cli(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    exe: Path,
    action: str,
    run_with: Callable[[Callable[[list[str]], int], tuple[str, ...]], int] | None = None,
) -> tuple[int, externalpatch.CliLog]:
    """Run ``--cli action`` and read its log; ``run_with`` runs it through :func:`run_tool`."""
    # In the prefix: the Sandbox hides Nadare's cache, and the prefix is writable there.
    log = Path(backend.prefix()) / "nadare-external" / tool.id / f"{action}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.unlink(missing_ok=True)
    args = ("--cli", action, "--game", _unix_to_wine(root), "--log", _unix_to_wine(log))
    runner = _timed(backend, root, tool, exe)
    error: externalpatch.ExternalToolError | None = None
    try:
        code = run_with(runner, args) if run_with else runner([str(exe), *args])
    except externalpatch.ExternalToolError as exc:
        code, error = 1, exc
    try:
        result = externalpatch.parse_cli_log(log.read_text("utf-8", "replace"))
    except OSError:
        result = externalpatch.CliLog()
    if result.error:
        raise externalpatch.ExternalToolError(f"{tool.short}: {result.error}")
    if error is not None:
        raise error
    if code or not result.status:
        raise externalpatch.ExternalToolError(
            f"{tool.short} stopped with code {code} without saying why (see the log)"
        )
    return code, result


def _remove_overlays(backend: Any, root: Path, tool: externalpatch.ExternalTool) -> None:
    """Take out a retired overlay of Nadare's (KiboTL, #2054) right before a patcher runs.

    Called once the patcher is in hand and its checks passed, so a run that cannot start leaves
    KiboTL alone. The patchers would stack on its files, and its backups would later put old
    Japanese files over theirs. A record whose files a game update already rewrote is dropped
    quietly: revert keeps a file the game rewrote. An overlay Nadare still offers is never
    removed unasked: the run stops and says to turn it off.
    """
    try:
        patches.recover(root)
        records = patches.applied_patches(root)
        offered_on = [
            r for r in records if r.id not in patchspecs.RETIRED and patches.in_place(root, r)
        ]
    except (patches.PatchError, OSError) as exc:
        raise BackendError(f"Could not check for the old KiboTL patch: {exc}") from exc
    if offered_on:
        title = _overlay_title(offered_on[0].id)
        raise BackendError(
            f"The {title} is on, and {tool.short} cannot go on top of it. Turn it off on the "
            "game page first."
        )
    for record in records:
        if record.id not in patchspecs.RETIRED:
            continue
        title = _overlay_title(record.id)
        visible = patches.in_place(root, record)
        if visible:
            backend.info(f"Removing the old {title} first (Nadare no longer offers it)")
        try:
            patches.revert(root, record.id, keep_backups=False)
        except (patches.PatchError, OSError) as exc:
            raise BackendError(
                f"Could not remove the old {title}, so nothing else was changed: {exc}. "
                "Repair files puts the original files back."
            ) from exc
        if visible:
            backend.info(f"The old {title} is out; the original files are back")


def _overlay_title(patch_id: str) -> str:
    return "KiboTL English patch" if patch_id == patchspecs.KIBOTL_EN.id else f"patch {patch_id}"


def _clear_the_way(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
) -> None:
    """Another tool's edits are in place: undo them first.

    A headless tool is undone by Nadare; a windowed one is opened for its own undo (Restore
    Japanese), and ``tool`` goes in only when its edits are all gone.
    """
    other = externalpatch.in_place(root)
    if other is None or other.id == tool.id:
        return
    if not other.headless:
        # Only its own window can undo it: open it for Restore Japanese, in the same press.
        backend.info(
            f"{other.short}'s translation is in the game. Nadare opens {other.short} so you can "
            f"choose Restore Japanese; the English from {tool.short} goes in after that"
        )
        if _run_windowed(backend, other, root, fetch_release, fetch_exe, then=tool) is not None:
            raise BackendError(_still_in(other, tool))
        externalpatch.clear_record(root, other.id)
        _say(
            getattr(getattr(backend, "ctx", None), "emit", None),
            "step",
            f"{other.short} is closed and the Japanese text is back. Putting in the English "
            f"from {tool.short}…",
        )
        return
    backend.info(f"Putting the Japanese text back from {other.short} before {tool.short}")
    restore(backend, other.id, fetch_release=fetch_release, fetch_exe=fetch_exe)


def run(
    backend: GameBackend,
    tool_id: str,
    *,
    consent: bool,
    fetch_release: ReleaseFn | None = None,
    fetch_exe: Callable[..., Path] | None = None,
) -> externalpatch.ExternalRecord | None:
    """Fetch the latest release, verify it, run it in the game's prefix and record its edits.

    ``None`` when the run left the tool's patch off (its own undo ran); the record is dropped.
    Another tool's edits are undone first (``_clear_the_way``): two patchers never stack.
    """
    tool = _tool(backend, tool_id)
    if not consent:
        raise BackendError(f"{tool.short} runs only after you accept the notice")
    root = _root(backend)
    if tool.headless:
        _need_display(tool)
    _ready(backend, tool)
    if tool.headless:

        def prepare() -> None:  # the patcher is in hand: clear what it cannot go on top of
            _clear_the_way(backend, tool, root, fetch_release, fetch_exe)
            _remove_overlays(backend, root, tool)

        record = _run_headless(backend, tool, root, fetch_release, fetch_exe, prepare=prepare)
    else:
        _clear_the_way(backend, tool, root, fetch_release, fetch_exe)
        record = _run_windowed(backend, tool, root, fetch_release, fetch_exe)
    externalpatch.drop_undone(root, keep=tool.id)
    return record


def _run_windowed(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
    *,
    then: externalpatch.ExternalTool | None = None,
) -> externalpatch.ExternalRecord | None:
    """Open the tool's window. With ``then``, only to undo it before ``then`` goes in."""
    try:
        externalpatch.write_launcher_config(tool, root)
        _link_into_prefix(backend, tool, root)
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(
            f"Could not prepare the game for {tool.short}: {exc.strerror or exc}"
        ) from exc
    release_fn = fetch_release or externalpatch.fetch_release
    exe_fn = fetch_exe or externalpatch.fetch_exe
    ctx = getattr(backend, "ctx", None)
    emit = getattr(ctx, "emit", None)
    try:
        tag, exe, offline = _get_exe(backend, tool, release_fn, exe_fn, emit, ctx)
        _remove_overlays(backend, root, tool)
        opened = open_step(tool) if then is None else undo_step(tool, then)
        if offline:
            opened += (
                f" GitHub cannot be reached, so this is the {tool.short} downloaded earlier "
                f"({tag})"
            )
            opened += (
                "; it may still need the internet for its translations." if then is None else "."
            )
        digest = externalpatch.sha256_file(Path(exe))
        if emit is not None:
            emit(Event("step", f"Starting {tool.short}…"))  # until its own window shows (#2044)
        backend.info(f"Running {tool.short}; finish its steps in its own window")  # type: ignore[attr-defined]
        record = externalpatch.run_tool(
            tool,
            root,
            Path(exe),
            tag=tag,
            exe_sha256=digest,
            run_in_prefix=_in_prefix(backend, root, lambda: _say(emit, "step", opened)),
            consent=True,
            game_build=lambda: patchspecs.installed_build(tool.kind, root),
        )
    except externalpatch.ExternalToolUnchanged as exc:
        # The player closed it: only looked, or applied what was already there.
        if then is not None:
            if exc.record is not None and externalpatch.state(root, exc.record) in (
                externalpatch.IN_PLACE
            ):
                raise BackendError(_still_in(tool, then)) from exc
            return None
        if exc.record is not None and externalpatch.state(root, exc.record) == "partial":
            raise BackendError(
                f"{tool.short} closed without changes, and a game update put some Japanese text "
                f"back. Open {tool.short}, apply your language again and close it, then press "
                "Launch."
            ) from exc
        if exc.record is None:
            raise BackendError(
                f"{tool.short} closed without changing the game files, so the game is still in "
                f"Japanese. Open {tool.short} again, choose your language and apply it before "
                "closing it."
            ) from exc
        _say(
            emit,
            "done",
            f"{tool.short} closed without changes: the translation is still in place. "
            "Press Launch in Nadare to play.",
        )
        return exc.record
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(f"Could not run {tool.short}: {exc.strerror or exc}") from exc
    if record is None:
        backend.info(  # type: ignore[attr-defined]
            f"{tool.short}'s patch is off: the original Japanese files are back."
        )
        if then is not None:
            return None  # the run goes on to ``then``: its line ends it
        _say(emit, "done", f"{tool.short}'s translation is off: the Japanese text is back.")
        return None
    if then is not None:
        return record  # applied again instead of undone: the caller says so, nothing is done
    backend.info(  # type: ignore[attr-defined]
        f"{tool.short} changed {len(record.files)} game files. {tool.undo_hint} to undo it."
    )
    _say(
        emit,
        "done",
        f"Translated with {tool.short}. Press Launch in Nadare to start the game; "
        f"{tool.short} does not need to be open.",
    )
    return record


def _cache(tool: externalpatch.ExternalTool) -> Path:
    return paths.cache_dir() / "external" / tool.id


def _get_exe(
    backend: GameBackend,
    tool: externalpatch.ExternalTool,
    release_fn: Callable[[externalpatch.ExternalTool], externalpatch.Release],
    exe_fn: Callable[..., Path],
    emit: Callable[[Event], None] | None,
    ctx: Any,
    *,
    keep: tuple[str, ...] = (),
) -> tuple[str, Path, bool]:
    """The tag and exe to run, and whether it is the offline copy (GitHub was unreachable)."""
    cache = _cache(tool)
    try:
        release = release_fn(tool)
    except externalpatch.ReleaseLookupError as exc:
        cached = externalpatch.cached_exe(tool, cache)
        if cached is None:
            raise BackendError(
                f"{exc}. There is no {tool.short} downloaded earlier to use without the "
                "internet; connect and try again."
            ) from exc
        tag, exe = cached
        backend.info(f"{exc}; using the {tool.short} {tag} downloaded earlier")  # type: ignore[attr-defined]
        return tag, exe, True
    backend.info(f"Fetching {tool.short} {release.tag}")  # type: ignore[attr-defined]
    exe = Path(exe_fn(tool, release, cache, emit=emit, cancel=getattr(ctx, "cancel", None)))
    try:
        freed = externalpatch.prune_cache(tool, cache, keep=(release.tag, *keep))
    except OSError as exc:  # an old copy left behind is not worth failing the run
        log.debug("could not remove older %s copies: %s", tool.short, exc)
    else:
        if freed:
            backend.info(f"Removed older {tool.short} copies ({human_size(freed)})")  # type: ignore[attr-defined]
    return release.tag, exe, False


def _say(emit: Callable[[Event], None] | None, kind: str, message: str) -> None:
    if emit is not None:
        emit(Event(kind, message))


def _not_ready(tool: externalpatch.ExternalTool, message: str) -> str:
    return (
        f"English from {tool.short} is not ready for this game version yet. {message} "
        "If the game has not been started since it was installed or updated, start it once "
        "so it downloads its files, then try again."
    )


def _run_headless(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
    *,
    prepare: Callable[[], None] = lambda: None,
) -> externalpatch.ExternalRecord | None:
    emit = getattr(getattr(backend, "ctx", None), "emit", None)
    done = f"English from {tool.short} is in the game. Press Launch as usual."
    try:
        # Not ``reuse``: install with the latest; keep the copy that made the record for undo.
        tag, exe, digest = _fetch(
            backend, tool, fetch_release, fetch_exe, keep=_record_tag(root, tool)
        )
        other = externalpatch.in_place(root)
        if other is not None and other.id != tool.id:
            # Before another tool's translation is taken out: can this one go in at all?
            # (wrong_build comes from the game's manifests, whatever the text files hold.)
            _code, early = _cli(backend, tool, root, exe, "status")
            if early.status == "wrong_build":
                raise externalpatch.ExternalToolError(_not_ready(tool, early.message))
            if early.status == "not_found":
                raise externalpatch.ExternalToolError(f"{tool.short}: {early.message}")
        prepare()  # the patcher is in hand: now take out what it cannot go on top of
        _code, probe = _cli(backend, tool, root, exe, "status")
        if probe.status == "wrong_build":
            raise externalpatch.ExternalToolError(_not_ready(tool, probe.message))
        if probe.status not in ("stock", "mixed", "patched"):
            raise externalpatch.ExternalToolError(f"{tool.short}: {probe.message}")
        if probe.status == "patched":
            record = externalpatch.load_record(root, tool.id)
            if externalpatch.state(root, record) == "applied":
                backend.info(f"English from {tool.short} is already in the game")
                _say(emit, "done", done)
                return record
            # Put in outside Nadare (or its record was lost): Nadare could not undo it. Undo it
            # with the patcher's own backups and apply it again, recorded this time.
            backend.info(
                f"English from {tool.short} is in the game, but Nadare did not put it there. "
                "Putting the Japanese text back and applying it again, so Nadare can undo it "
                "later"
            )
            _code, back = _cli(backend, tool, root, exe, "restore")
            if back.status != "stock":
                raise externalpatch.ExternalToolError(f"{tool.short}: {back.message}")
            externalpatch.clear_record(root, tool.id)
        backend.info(f"Running {tool.short} {tag} (no window; it takes a few seconds)")
        _say(emit, "step", f"Putting in the English from {tool.short} (a few seconds)…")
        made: list[externalpatch.ExternalRecord | None] = []

        def through_record(runner: Callable[[list[str]], int], args: tuple[str, ...]) -> int:
            made.append(
                externalpatch.run_tool(
                    tool, root, exe, tag=tag, exe_sha256=digest, run_in_prefix=runner,
                    consent=True, args=args,
                    game_build=lambda: patchspecs.installed_build(tool.kind, root),
                )
            )
            return 0

        try:
            _code, result = _cli(backend, tool, root, exe, "install", through_record)
            if result.status != "patched":
                raise externalpatch.ExternalToolError(
                    f"{tool.short} finished, but the patch is not fully on: {result.message}"
                )
        except BaseException:
            # Stopped part way: the page offers to apply again instead of showing it as on.
            externalpatch.mark_incomplete(root, tool.id)
            raise
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(f"Could not run {tool.short}: {exc.strerror or exc}") from exc
    record = made[0] if made else None
    count = len(record.files) if record is not None else 0
    backend.info(
        f"{tool.short} {result.patch or tag} put English into the game ({count} files). "
        f"{tool.undo_hint} to undo it."
    )
    _say(emit, "done", done)
    return record


def restore(
    backend: GameBackend,
    tool_id: str,
    *,
    fetch_release: ReleaseFn | None = None,
    fetch_exe: Callable[..., Path] | None = None,
) -> None:
    """Put the Japanese text back with the tool's own undo (a headless tool only).

    Uses the patcher that made the record when it is still cached: a newer one may be made
    for another game build and refuse.
    """
    tool = _tool(backend, tool_id)
    root = _root(backend)
    record = externalpatch.load_record(root, tool.id)
    if record is not None and externalpatch.state(root, record) == "undone":
        # A game update or Repair already put the Japanese files back: only the record is left.
        externalpatch.clear_record(root, tool.id)
        externalpatch.drop_undone(root)
        backend.info("The game files are already Japanese; nothing to undo.")  # type: ignore[attr-defined]
        return
    if not tool.headless:
        raise BackendError(f"{tool.short} undoes its changes in its own window. {tool.undo_hint}.")
    _need_display(tool)
    _ready(backend, tool)
    try:
        _tag, exe, _digest = _fetch(backend, tool, fetch_release, fetch_exe, reuse=record)
        _code, result = _cli(backend, tool, root, exe, "restore")
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(f"Could not run {tool.short}: {exc.strerror or exc}") from exc
    if result.status == "wrong_build" and externalpatch.state(root, record) not in (
        externalpatch.IN_PLACE
    ):
        # A game update already replaced the patched files: nothing of it is left.
        externalpatch.clear_record(root, tool.id)
        backend.info("The game files are already Japanese (a game update replaced them).")
        return
    if result.status != "stock":
        raise BackendError(f"{tool.short}: {result.message}")
    externalpatch.clear_record(root, tool.id)
    externalpatch.drop_undone(root)
    backend.info(f"The original Japanese text is back ({tool.short}'s changes were undone).")


def warn_if_changed(backend: GameBackend) -> bool:
    """After an update or a repair: say so when it put back some of a tool's files."""
    if not offered(backend):
        return False
    try:
        root = _root(backend)
    except BackendError:
        return False
    for tool in offered(backend):
        try:
            state = externalpatch.state(root, externalpatch.load_record(root, tool.id))
        except OSError:
            continue
        if state == "partial":
            backend.info(tool.partial_hint or f"Some of {tool.short}'s changes were undone.")  # type: ignore[attr-defined]
            return True
        if state == "undone":
            backend.info(  # type: ignore[attr-defined]
                f"{tool.short}'s changes are no longer in the game files (this update or "
                "repair replaced them)."
            )
            return True
    return False


def forget(backend: GameBackend, tool_id: str) -> None:
    """Drop Nadare's record of the tool's edits (the files themselves are not touched)."""
    tool = _tool(backend, tool_id)
    root = _root(backend)
    record = externalpatch.load_record(root, tool.id)
    if externalpatch.state(root, record) in externalpatch.IN_PLACE:
        raise BackendError(
            f"{tool.short}'s changes are still in the game files. {tool.undo_hint} first."
        )
    externalpatch.clear_record(root, tool.id)
