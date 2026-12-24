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
import stat
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    atomicfile,
    externalpatch,
    gameversion,
    nativedll,
    patches,
    patchspecs,
    paths,
    storage,
)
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


def status(backend: GameBackend, tool_id: str) -> str:
    """``none``, ``applied``, ``partial`` or ``undone`` (the originals are back)."""
    tool = _tool(backend, tool_id)
    root = storage.installed_root(backend)
    return externalpatch.state(root, externalpatch.load_record(root, tool.id))


def status_line(backend: GameBackend, tool: externalpatch.ExternalTool) -> str:
    record = externalpatch.load_record(storage.installed_root(backend), tool.id)
    state = externalpatch.state(storage.installed_root(backend), record)
    line = f"{tool.id} {state}"
    if record is not None:
        line += f" ({tool.short} {record.tag})"
    if state == "partial" and tool.partial_hint:
        line += f": {tool.partial_hint}"
    return line


def _takes_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is p.VAR_KEYWORD for p in params)


def _in_prefix(
    backend: Any,
    root: Path,
    on_start: Callable[[], None] | None = None,
    *,
    sandbox: bool = False,
    read_only: tuple[Path, ...] = (),
    tool: externalpatch.ExternalTool | None = None,
) -> Callable[[list[str]], int]:
    """Run in the game's prefix; ``on_start`` fires once the command is ready to start.

    The command can first copy the Steam Runtime with its own step line; ``on_start``
    comes after it, so the page says the tool's window is open rather than the copy (rc3).
    ``sandbox``: in the Sandbox with no network (a headless patcher, #2054).
    """

    def run(args: list[str]) -> int:
        extra_ro: tuple[Path, ...] = ()
        overrides: tuple[str, ...] = ()
        if tool is not None and tool.native_dlls:
            cancel = getattr(getattr(backend, "ctx", None), "cancel", None)
            if args:
                extra_ro = nativedll.ensure_for_tool(
                    tool, Path(args[0]), root, _cache(tool), cancel=cancel
                )
            overrides = nativedll.overrides_for_tool(tool)
        kw: dict[str, Any] = {}
        if overrides and _takes_kwarg(backend.run_in_prefix, "dll_overrides"):
            kw["dll_overrides"] = overrides
        if sandbox:
            return int(
                backend.run_in_prefix(
                    args, root, sandbox=True, read_only=(*read_only, *extra_ro), **kw
                )
            )
        if on_start is not None:
            if _takes_kwarg(backend.run_in_prefix, "on_start"):
                return int(backend.run_in_prefix(args, root, on_start=on_start, **kw))
            on_start()
        return int(backend.run_in_prefix(args, root, **kw))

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
def _leftover_in(other: externalpatch.ExternalTool, tool: externalpatch.ExternalTool) -> str:
    return (
        f"{other.short}'s translation is still in some game files, so the English from "
        f"{tool.short} was not put in. Choose {other.short} in the Language row, choose "
        f"Restore Japanese in its window and close it, then choose {tool.short} again."
    )


def _unix_to_wine(path: Path) -> str:
    """The Z: drive path Wine gives a Linux path."""
    return "Z:" + str(path).replace("/", "\\")


def _timed(
    backend: Any, root: Path, tool: externalpatch.ExternalTool, exe: Path
) -> Callable[[list[str]], int]:
    """Run in the prefix, in the Sandbox with no network, stopping the tool after
    :data:`HEADLESS_TIMEOUT` seconds."""
    base = _in_prefix(backend, root, sandbox=True, read_only=(exe,), tool=tool)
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


def _check_prefix_parents(
    prefix: Path,
    parts: tuple[str, ...],
    *,
    error_type: type[Exception] = BackendError,
) -> None:
    """Refuse any symlink or non-directory along parent components under ``prefix`` (#2267)."""
    cur = prefix
    for part in parts:
        cur = cur / part
        try:
            mode = cur.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise error_type(f"cannot inspect {part} in the Wine prefix: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise error_type(
                f"{part} in this game's Wine prefix is a symlink; remove it and retry"
            )
        if not stat.S_ISDIR(mode):
            raise error_type(f"{part} in this game's Wine prefix is not a folder")


def _link_into_prefix(backend: Any, tool: externalpatch.ExternalTool, root: Path) -> None:
    """Put the game where the tool looks for it in the prefix (it refuses other drives).

    The default install already lives there. A game installed elsewhere gets a link; a link
    left from an older folder is replaced; a real folder in the way is never touched.
    """
    prefix_fn = getattr(backend, "prefix", None)
    if not tool.prefix_path or not callable(prefix_fn):
        return
    prefix = Path(prefix_fn())
    _check_prefix_parents(prefix, Path(tool.prefix_path).parts[:-1])
    link = prefix / tool.prefix_path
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
ReleaseListFn = Callable[[externalpatch.ExternalTool], list[externalpatch.Release]]

#: How many releases one press may try, newest first: the newest and up to 3 older ones (#2131).
MAX_TOOL_ATTEMPTS = 4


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
    storage.require_backend(backend)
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
    fetch_releases: ReleaseListFn | None = None,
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
        fetch_release,
        fetch_exe or externalpatch.fetch_exe,
        getattr(ctx, "emit", None),
        ctx,
        keep=keep,
        releases_fn=fetch_releases,
    )
    return tag, exe, externalpatch.sha256_file(exe)


def _cli(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    exe: Path,
    action: str,
    run_with: Callable[[Callable[[list[str]], int], tuple[str, ...]], int] | None = None,
    *,
    tag: str = "",
) -> tuple[int, externalpatch.CliLog]:
    """Run ``--cli action`` and read its log; ``run_with`` runs it through :func:`run_tool`.

    ``tag``: the release being tried. When it ends at once without saying why, that is a crash
    at start (:class:`ExternalToolCrashedAtStart`); only for ``status``, which changes no file.
    """
    # In the prefix: the Sandbox hides Nadare's cache, and the prefix is writable there.
    prefix = Path(backend.prefix())
    _check_prefix_parents(
        prefix, ("nadare-external", tool.id), error_type=externalpatch.ExternalToolError
    )
    log = prefix / "nadare-external" / tool.id / f"{action}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.unlink(missing_ok=True)
    args = ("--cli", action, "--game", _unix_to_wine(root), "--log", _unix_to_wine(log))
    runner = _timed(backend, root, tool, exe)
    error: externalpatch.ExternalToolError | None = None
    began = time.monotonic()
    try:
        code = run_with(runner, args) if run_with else runner([str(exe), *args])
    except externalpatch.ExternalToolError as exc:
        code, error = 1, exc
    try:
        _check_prefix_parents(
            prefix, ("nadare-external", tool.id), error_type=externalpatch.ExternalToolError
        )
        result = externalpatch.parse_cli_log(
            atomicfile.read_regular_text(log, errors="replace")
        )
    except (OSError, externalpatch.ExternalToolError):
        result = externalpatch.CliLog()
    if result.error:
        raise externalpatch.ExternalToolError(f"{tool.short}: {result.error}")
    if error is not None:
        raise error
    quick = time.monotonic() - began <= externalpatch.CRASH_AT_START_SECONDS
    if tag and code and not result.status and quick:
        raise externalpatch.ExternalToolCrashedAtStart(
            f"{tool.short} exited with code {code} without changing game files",
            tag=tag,
            code=code,
        )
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


def _created_target(root: Path, rel: str) -> Path | None:
    """The regular file to remove for a tool-created path, or ``None`` if unsafe or a link."""
    try:
        externalpatch._safe_rel(root, rel)
    except externalpatch.ExternalToolError:
        return None
    probe = root
    for part in Path(rel).parts:
        probe = probe / part
        if probe.is_symlink():
            return None
    if probe.exists() and not probe.is_file():
        return None
    return probe


def _remove_created(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    record: externalpatch.ExternalRecord,
    names: Iterable[str],
) -> None:
    """Delete the files ``tool`` added, where they still hold what it wrote."""
    for rel in names:
        target = _created_target(root, rel)
        try:
            if target is None or externalpatch.sha256_file(target) != record.files.get(rel):
                # The player put another file here since the patch: it is theirs (#2594).
                backend.info(f"Kept {rel}: it changed after {tool.short} created it")
                continue
            target.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise BackendError(
                f"Could not remove {rel} created by {tool.short}: {exc.strerror or exc}"
            ) from exc


def _try_repair_restore(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    record: externalpatch.ExternalRecord | None,
) -> bool:
    """Undo a windowed tool without its window by re-fetching its recorded files via Repair.

    Returns ``True`` when the files are restored, the marker matches pre-patch, created files
    are removed and the record is dropped. Returns ``False`` when Repair cannot restore this
    record (nothing was changed; the caller falls back to the tool's own window). Raises
    :class:`BackendError` when a download or the post-restore marker check fails (the record
    is kept and no created files are deleted).
    """
    if not (
        callable(getattr(backend, "plan", None))
        and callable(getattr(backend, "repair_files", None))
    ):
        return False
    if record is None or not record.files:
        return False
    if not tool.marker or not (record.marker_sha256 or record.earlier_markers):
        backend.info(
            f"Cannot undo {tool.short} via Repair (no pre-patch marker is recorded); "
            f"opening {tool.short} instead."
        )
        return False
    try:
        plan = backend.plan()
    except (BackendError, OSError) as exc:
        backend.info(
            f"Cannot undo {tool.short} via Repair ({exc}); opening {tool.short} instead."
        )
        return False
    installed = getattr(backend, "_installed_version", lambda: None)()
    if installed and not gameversion.versions_equal(installed, plan.version):
        # Only some files are fetched here: from another version they would not fit the rest.
        backend.info(
            f"Cannot undo {tool.short} via Repair (the game is version {installed} and the "
            f"download information is for version {plan.version}); opening {tool.short} instead."
        )
        return False
    manifest_paths = {rf.path for rf in plan.files}
    created_set = set(record.created)
    to_repair = [rel for rel in sorted(record.files) if rel in manifest_paths]
    to_delete = [
        rel for rel in sorted(record.files) if rel not in manifest_paths and rel in created_set
    ]
    unrestorable = [
        rel for rel in sorted(record.files) if rel not in manifest_paths and rel not in created_set
    ]
    # The record lists changed and created files only, not deleted ones: a listed file under
    # the tool's own folders that is gone now is re-fetched too, or the undo leaves a hole.
    scanned = tuple(tool.scan_paths)
    for rel in sorted(manifest_paths - set(to_repair)):
        if any(rel == sp or rel.startswith(sp.rstrip("/") + "/") for sp in scanned):
            if not (root / rel).exists():
                to_repair.append(rel)
    if tool.marker not in to_repair and not externalpatch.marker_matches_original(
        tool, root, record
    ):
        if tool.marker in manifest_paths:
            to_repair.append(tool.marker)
        else:
            unrestorable.append(tool.marker)
    if unrestorable:
        listed = ", ".join(unrestorable[:3])
        if len(unrestorable) > 3:
            listed += f" (+{len(unrestorable) - 3} more)"
        backend.info(
            f"Cannot undo {tool.short} via Repair ({listed} not in the game's file list); "
            f"opening {tool.short} instead."
        )
        return False
    delete_targets: list[tuple[str, Path]] = []
    for rel in to_delete:
        target = _created_target(root, rel)
        if target is None:
            backend.info(
                f"Cannot undo {tool.short} via Repair ({rel} is not a regular file in the game "
                f"folder); opening {tool.short} instead."
            )
            return False
        delete_targets.append((rel, target))

    emit = getattr(getattr(backend, "ctx", None), "emit", None)
    _say(emit, "step", f"Restoring the original Japanese files (undoing {tool.short})…")
    backend.info(f"Restoring {len(to_repair)} original game file(s) to undo {tool.short}")
    if to_repair:
        backend.repair_files(to_repair, plan=plan)
    if not externalpatch.marker_matches_original(tool, root, record):
        raise BackendError(
            f"Could not confirm {tool.short}'s changes are gone: the marker file "
            f"({tool.marker}) does not match its pre-patch bytes. The record was kept and no "
            "files were deleted."
        )
    _remove_created(backend, tool, root, record, [rel for rel, _target in delete_targets])
    externalpatch.clear_record(root, tool.id)
    return True


def _clear_the_way(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
) -> externalpatch.ExternalTool | None:
    """Another tool's edits are in place: undo them first.

    A headless tool is undone by Nadare; a windowed one is restored via Repair when every
    recorded file can be re-fetched or removed, otherwise opened for its own undo (Restore
    Japanese), and ``tool`` goes in only when its edits are all gone. Returns the windowed
    tool undone via Repair: files it changed that its record never listed may still hold its
    text, and the caller opens its window if ``tool`` finds such text (#2149).
    """
    other = externalpatch.in_place(root)
    if other is None or other.id == tool.id:
        return None
    if not other.headless:
        record = externalpatch.load_record(root, other.id)
        if _try_repair_restore(backend, other, root, record):
            _say(
                getattr(getattr(backend, "ctx", None), "emit", None),
                "step",
                f"The Japanese text is back ({other.short}'s changes were undone). Putting in "
                f"the English from {tool.short}…",
            )
            return other
        _undo_in_window(backend, other, tool, root, fetch_release, fetch_exe)
        return None
    backend.info(f"Putting the Japanese text back from {other.short} before {tool.short}")
    restore(backend, other.id, fetch_release=fetch_release, fetch_exe=fetch_exe)
    return None


def _undo_in_window(
    backend: Any,
    other: externalpatch.ExternalTool,
    tool: externalpatch.ExternalTool,
    root: Path,
    fetch_release: ReleaseFn | None,
    fetch_exe: Callable[..., Path] | None,
    *,
    after_repair: bool = False,
) -> None:
    """Open ``other``'s own window for Restore Japanese, in the same press as ``tool``.

    ``after_repair``: the Repair undo already ran; the caller checks the result with ``tool``
    and only then forgets ``other``'s record and tells the player the Japanese text is back.
    """
    backend.info(
        f"{other.short}'s translation is in the game. Nadare opens {other.short} so you can "
        f"choose Restore Japanese; the English from {tool.short} goes in after that"
    )
    if _run_windowed(backend, other, root, fetch_release, fetch_exe, then=tool) is not None:
        raise BackendError(_still_in(other, tool))
    if after_repair:
        return
    externalpatch.clear_record(root, other.id)
    _say(
        getattr(getattr(backend, "ctx", None), "emit", None),
        "step",
        f"{other.short} is closed and the Japanese text is back. Putting in the English "
        f"from {tool.short}…",
    )


def run(
    backend: GameBackend,
    tool_id: str,
    *,
    consent: bool,
    fetch_release: ReleaseFn | None = None,
    fetch_exe: Callable[..., Path] | None = None,
    fetch_releases: ReleaseListFn | None = None,
) -> externalpatch.ExternalRecord | None:
    """Fetch the latest release, verify it, run it in the game's prefix and record its edits.

    ``None`` when the run left the tool's patch off (its own undo ran); the record is dropped.
    Another tool's edits are undone first (``_clear_the_way``): two patchers never stack.
    ``fetch_releases`` may supply the whole list, newest first, so a release that crashes at
    start can be recorded and the next older one tried (#2131).
    """
    tool = _tool(backend, tool_id)
    off = externalpatch.switched_off().get(tool.id)
    if off is not None:
        # The index turned this tool off (#2060): it is not fetched or run. Undoing its edits
        # (restore, forget) stays allowed so no game is stuck patched.
        raise BackendError(f"{tool.short} is turned off for now: {off}")
    if not consent:
        raise BackendError(f"{tool.short} runs only after you accept the notice")
    root = storage.installed_root(backend)
    if tool.headless:
        _need_display(tool)
    _ready(backend, tool)
    if tool.headless:

        held: dict[str, externalpatch.ExternalRecord | None] = {}

        def prepare() -> externalpatch.ExternalTool | None:  # clear what it cannot go on top of
            other = externalpatch.in_place(root)
            held["record"] = externalpatch.load_record(root, other.id) if other else None
            undone = _clear_the_way(backend, tool, root, fetch_release, fetch_exe)
            _remove_overlays(backend, root, tool)
            return undone

        def leftover(undone: externalpatch.ExternalTool) -> None:  # its text outlived Repair
            # Its record goes back first: its earlier markers tell Restore Japanese from a new
            # apply, and a window closed unchanged is seen as such (#2149).
            if held.get("record") is not None:
                externalpatch.save_record(root, held["record"])
            _undo_in_window(
                backend, undone, tool, root, fetch_release, fetch_exe, after_repair=True
            )

        record = _run_headless(
            backend,
            tool,
            root,
            fetch_release,
            fetch_exe,
            prepare=prepare,
            leftover=leftover,
            fetch_releases=fetch_releases,
        )
    else:
        record = _run_windowed(
            backend,
            tool,
            root,
            fetch_release,
            fetch_exe,
            prepare=lambda: _clear_the_way(backend, tool, root, fetch_release, fetch_exe),
            releases_fn=fetch_releases,
        )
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
    prepare: Callable[[], object] = lambda: None,
    releases_fn: ReleaseListFn | None = None,
) -> externalpatch.ExternalRecord | None:
    """Open the tool's window. With ``then``, only to undo it before ``then`` goes in.

    ``prepare`` takes another tool's edits out. It runs once this tool is on disk, so a failed
    download leaves the game as it was.

    A release that crashes at start is recorded and the next older one opened, newest first,
    each announced on the info line (#2131). The undo before a switch uses the same fallback:
    a version that cannot start can still be replaced by one that can, and every step is said.
    """
    exe_fn = fetch_exe or externalpatch.fetch_exe
    cache = _cache(tool)
    ctx = getattr(backend, "ctx", None)
    emit = getattr(ctx, "emit", None)
    releases_seen: list[externalpatch.Release] | None = None
    # A release that started here before and now crashes at start means the setup broke (#2327).
    known_good = externalpatch.load_history(tool, cache).last_good

    def release_list(_tool: externalpatch.ExternalTool) -> list[externalpatch.Release]:
        """The list fetched once, so a retry uses the same releases (#2131)."""
        nonlocal releases_seen
        if releases_seen is None:
            releases_seen = _release_list(tool, fetch_release, releases_fn)
        return releases_seen

    try:
        tag, exe, offline = _get_exe(
            backend,
            tool,
            None,
            exe_fn,
            emit,
            ctx,
            releases_fn=release_list,
        )
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    prepare()
    try:
        externalpatch.write_launcher_config(tool, root)
        _link_into_prefix(backend, tool, root)
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(
            f"Could not prepare the game for {tool.short}: {exc.strerror or exc}"
        ) from exc
    _remove_overlays(backend, root, tool)
    try:
        record = _run_windowed_once(backend, tool, root, tag, exe, offline, emit, then, cache)
    except externalpatch.ExternalToolCrashedAtStart as exc:
        if tag == known_good:
            raise BackendError(_setup_failed(tool, cache, tag, exc.code, then=then)) from exc
        tried = [(tag, exc.code)]
        older: list[externalpatch.Release] = []
        newest = tag
        if not offline:
            try:
                older, newest = _older_releases(tool, tag, release_list)
            except externalpatch.ExternalToolError:
                older, newest = [], tag  # the list is gone: say the one crash that happened
        externalpatch.mark_crashed_at_start(tool, cache, tag, newest=newest)
        crashed_tag, crashed_code = tag, exc.code
        for index, release in enumerate(older):
            backend.info(
                f"{tool.short} {externalpatch.version_label(tool, crashed_tag)} crashed at "
                f"start (code {crashed_code}) without changing the game; trying "
                f"{externalpatch.version_label(tool, release.tag)}"
            )
            try:
                next_exe = _download(backend, tool, release, exe_fn, emit, ctx)
            except externalpatch.ExternalToolError as download_error:
                raise BackendError(str(download_error)) from download_error
            try:
                record = _run_windowed_once(
                    backend, tool, root, release.tag, next_exe, False, emit, then, cache
                )
            except externalpatch.ExternalToolCrashedAtStart as next_exc:
                if release.tag == known_good:
                    raise BackendError(
                        _setup_failed(tool, cache, release.tag, next_exc.code, then=then)
                    ) from next_exc
                externalpatch.mark_crashed_at_start(tool, cache, release.tag, newest=newest)
                crashed_tag, crashed_code = release.tag, next_exc.code
                tried.append((release.tag, next_exc.code))
                if index == len(older) - 1:
                    break
                continue
            _prune_copies(backend, tool, cache, release.tag)
            return record
        missing = nativedll.missing_for_exe(tool, Path(exe))
        raise BackendError(_all_crashed(tool, tried, then=then, missing=missing)) from exc
    # The first release's older copies were pruned by _get_exe, before it ran.
    return record


def _run_windowed_once(
    backend: Any,
    tool: externalpatch.ExternalTool,
    root: Path,
    tag: str,
    exe: Path,
    offline: bool | str,
    emit: Callable[[Event], None] | None,
    then: externalpatch.ExternalTool | None,
    cache: Path,
) -> externalpatch.ExternalRecord | None:
    """One release's window and its outcome; a crash at start goes back to the caller."""
    opened = open_step(tool) if then is None else undo_step(tool, then)
    if offline:
        if offline == "rate_limit":
            opened += (
                " GitHub's hourly limit for this internet address is used up, so this is the "
                f"{tool.short} downloaded earlier ({tag})."
            )
        elif offline == "skipped":
            opened += (
                f" The newest {tool.short} crashed at start earlier, so this is the {tool.short} "
                f"downloaded earlier ({tag})."
            )
        else:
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
    started: list[float] = []

    def on_start() -> None:
        started.append(time.monotonic())
        _say(emit, "step", opened)

    try:
        record = externalpatch.run_tool(
            tool,
            root,
            Path(exe),
            tag=tag,
            exe_sha256=digest,
            run_in_prefix=_in_prefix(backend, root, on_start, tool=tool),
            consent=True,
            game_build=lambda: patchspecs.installed_build(tool.kind, root),
            started=lambda: started[0] if started else None,
        )
    except externalpatch.ExternalToolUnchanged as exc:
        externalpatch.mark_good(tool, cache, tag)
        # The player closed it: only looked, or applied what was already there.
        if exc.record is not None:  # files a game update removed are not Japanese back (#2144)
            exc.record = externalpatch.forget_missing(root, exc.record)
            if then is None:  # opened to undo: what differs is not taken as its text
                exc.record = externalpatch.trust_marker(root, tool, exc.record)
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
                "Play."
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
            "Press Play in Nadare to play.",
        )
        return exc.record
    except externalpatch.ExternalToolCrashedAtStart:
        raise  # the caller records it and may open an older release (#2131)
    except externalpatch.ExternalToolError as exc:
        raise BackendError(str(exc)) from exc
    except OSError as exc:
        raise BackendError(f"Could not run {tool.short}: {exc.strerror or exc}") from exc
    externalpatch.mark_good(tool, cache, tag)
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
        f"Translated with {tool.short}. Press Play in Nadare to start the game; "
        f"{tool.short} does not need to be open.",
    )
    return record


def _setup_failed(
    tool: externalpatch.ExternalTool,
    cache: Path,
    tag: str,
    code: int,
    *,
    then: externalpatch.ExternalTool | None = None,
) -> str:
    """A release known to start here crashed at start: blame the setup, not releases (#2327).

    Every crash on record is dropped, since the setup may have caused those too.
    """
    externalpatch.forget_crashes(tool, cache)
    text = (
        f"{tool.short} {externalpatch.version_label(tool, tag)} started here before and now "
        f"fails at start (code {code}), so the cause is most likely this game's Wine prefix or "
        f"the drive it is on, not {tool.short}. Check that the drive is mounted and that the "
        "game and prefix folders belong to you, or use Rebuild Wine prefix, then try again."
    )
    if then is not None:
        return (
            f"{text} Its translation is still in the game, so the English from {then.short} "
            "was not put in."
        )
    return f"{text} The game's files are unchanged."


def _all_crashed(
    tool: externalpatch.ExternalTool,
    tried: list[tuple[str, int]],
    *,
    then: externalpatch.ExternalTool | None = None,
    missing: tuple[str, ...] = (),
) -> str:
    """One clear error when every release crashed at start (#2131 points 5 and 6).

    ``missing``: native DLLs that could not be placed next to the tool, named in the error.
    """
    versions = ", ".join(
        f"{externalpatch.version_label(tool, tag)} (code {code})" for tag, code in tried
    )
    text = (
        f"{tool.short} itself failed to start: tried {versions}, and every one crashed at "
        "start without changing the game files."
    )
    hint = nativedll.missing_dll_hint(tool, missing) if missing else ""
    if hint:
        text = f"{text} {hint}"
    if then is not None:
        return (
            f"{text} Its translation is still in the game, so the English from {then.short} "
            "was not put in. Run Verify or Repair files in Nadare, then try the switch again."
        )
    return (
        f"{text} The game's files are unchanged. A newer {tool.short} release may fix this; "
        "try again later."
    )


def _release_list(
    tool: externalpatch.ExternalTool,
    release_fn: ReleaseFn | None,
    releases_fn: ReleaseListFn | None,
) -> list[externalpatch.Release]:
    """Releases to consider, newest first. A caller that supplies one release has no others."""
    if releases_fn is not None:
        found = list(releases_fn(tool))
    elif release_fn is not None:
        found = [release_fn(tool)]
    else:
        found = externalpatch.fetch_releases(tool)
    found = [release for release in found if isinstance(release, externalpatch.Release)]
    found.sort(key=lambda r: externalpatch._version_key(r.tag, tool.tag_prefix), reverse=True)
    unique: list[externalpatch.Release] = []
    seen: set[str] = set()
    for release in found:
        if release.tag not in seen:
            seen.add(release.tag)
            unique.append(release)
    return unique


def _chosen(
    tool: externalpatch.ExternalTool, cache: Path, releases: list[externalpatch.Release]
) -> tuple[list[externalpatch.Release], str]:
    """The releases that may be tried: recorded-bad ones skipped, at most MAX_TOOL_ATTEMPTS."""
    newest = releases[0].tag if releases else ""
    skipped = externalpatch.load_history(tool, cache).skipped(tool, newest)
    chosen = [release for release in releases if release.tag not in skipped]
    return chosen[:MAX_TOOL_ATTEMPTS], newest


def _older_releases(
    tool: externalpatch.ExternalTool,
    first: str,
    releases_fn: ReleaseListFn,
) -> tuple[list[externalpatch.Release], str]:
    """Up to 3 releases older than ``first``, newest first, and the newest release seen."""
    chosen, newest = _chosen(tool, _cache(tool), releases_fn(tool))
    first_key = externalpatch._version_key(first, tool.tag_prefix)
    older = [
        release
        for release in chosen
        if externalpatch._version_key(release.tag, tool.tag_prefix) < first_key
    ]
    return older[: MAX_TOOL_ATTEMPTS - 1], newest


def _download(
    backend: Any,
    tool: externalpatch.ExternalTool,
    release: externalpatch.Release,
    exe_fn: Callable[..., Path],
    emit: Callable[[Event], None] | None,
    ctx: Any,
) -> Path:
    """Download and verify one release; same checks and step line as before (#2131)."""
    backend.info(f"Fetching {tool.short} {release.tag}")  # type: ignore[attr-defined]
    return Path(
        exe_fn(
            tool,
            release,
            _cache(tool),
            emit=emit,
            cancel=getattr(ctx, "cancel", None),
        )
    )


def _prune_copies(
    backend: Any,
    tool: externalpatch.ExternalTool,
    cache: Path,
    tag: str,
    *keep: str,
) -> None:
    """Drop older copies, keeping the one just used and the last good one (#2131)."""
    try:
        freed = externalpatch.prune_cache(tool, cache, keep=tuple(t for t in (tag, *keep) if t))
    except OSError as exc:  # an old copy left behind is not worth failing the run
        log.debug("could not remove older %s copies: %s", tool.short, exc)
        return
    if freed:
        backend.info(f"Removed older {tool.short} copies ({human_size(freed)})")  # type: ignore[attr-defined]


def _cache(tool: externalpatch.ExternalTool) -> Path:
    return paths.cache_dir() / "external" / tool.id


def _get_exe(
    backend: GameBackend,
    tool: externalpatch.ExternalTool,
    release_fn: ReleaseFn | None,
    exe_fn: Callable[..., Path],
    emit: Callable[[Event], None] | None,
    ctx: Any,
    *,
    keep: tuple[str, ...] = (),
    releases_fn: ReleaseListFn | None = None,
) -> tuple[str, Path, bool | str]:
    """The tag and exe to run first, and whether it is the offline copy.

    A release recorded as crashed at start is skipped while no newer one exists (#2131).
    """
    cache = _cache(tool)
    try:
        releases = _release_list(tool, release_fn, releases_fn)
    except externalpatch.ReleaseLookupError as exc:
        cached = _cached_offline(backend, tool, cache, exc)
        tag, exe = cached
        reason: bool | str = (
            "rate_limit" if isinstance(exc, externalpatch.RateLimitError) else True
        )
        return tag, exe, reason
    chosen, newest = _chosen(tool, cache, releases)
    if not chosen:
        if releases:
            history = externalpatch.load_history(tool, cache)
            cached = externalpatch.cached_exe(
                tool, cache, prefer=history.last_good, skip=history.skipped(tool, newest)
            )
            if cached is not None:
                tag, exe = cached
                log.debug(
                    "external %s: using cached exe (%s) after newest crashed", tool.id, tag
                )
                backend.info(
                    f"{tool.short} {externalpatch.version_label(tool, newest)} crashed at start "
                    f"earlier and no older release is listed; using the {tool.short} {tag} "
                    "downloaded earlier"
                )
                return tag, exe, "skipped"
        raise BackendError(f"no usable {tool.short} release was found")
    release = chosen[0]
    exe = _download(backend, tool, release, exe_fn, emit, ctx)
    _prune_copies(backend, tool, cache, release.tag, *keep)
    return release.tag, exe, False


def _cached_offline(
    backend: Any,
    tool: externalpatch.ExternalTool,
    cache: Path,
    exc: externalpatch.ReleaseLookupError,
) -> tuple[str, Path]:
    """The copy to run without the internet: the last good one, never a crashed one (#2131)."""
    history = externalpatch.load_history(tool, cache)
    if history.last_good or history.bad:
        cached = externalpatch.cached_exe(
            tool, cache, prefer=history.last_good, skip=history.skipped(tool, "")
        )
    else:
        cached = externalpatch.cached_exe(tool, cache)  # nothing recorded: today's choice
    if cached is None:
        if isinstance(exc, externalpatch.RateLimitError):
            raise BackendError(
                f"{exc}. There is no {tool.short} downloaded earlier to use instead."
            ) from exc
        raise BackendError(
            f"{exc}. There is no {tool.short} downloaded earlier to use without the "
            "internet; connect and try again."
        ) from exc
    tag, exe = cached
    log.debug("external %s: using cached exe offline (%s)", tool.id, tag)
    backend.info(f"{exc}; using the {tool.short} {tag} downloaded earlier")  # type: ignore[attr-defined]
    return tag, exe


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
    prepare: Callable[[], externalpatch.ExternalTool | None] = lambda: None,
    leftover: Callable[[externalpatch.ExternalTool], None] = lambda undone: None,
    fetch_releases: ReleaseListFn | None = None,
) -> externalpatch.ExternalRecord | None:
    emit = getattr(getattr(backend, "ctx", None), "emit", None)
    done = f"English from {tool.short} is in the game. Press Play as usual."
    known_good = externalpatch.load_history(tool, _cache(tool)).last_good  # #2327
    try:
        # Not ``reuse``: install with the latest; keep the copy that made the record for undo.
        tag, exe, digest = _fetch(
            backend,
            tool,
            fetch_release,
            fetch_exe,
            keep=_record_tag(root, tool),
            fetch_releases=fetch_releases,
        )
        other = externalpatch.in_place(root)
        if other is not None and other.id != tool.id:
            # Before another tool's translation is taken out: can this one go in at all?
            # (wrong_build comes from the game's manifests, whatever the text files hold.)
            _code, early = _cli(backend, tool, root, exe, "status", tag=tag)
            if early.status == "wrong_build":
                raise externalpatch.ExternalToolError(_not_ready(tool, early.message))
            if early.status == "not_found":
                raise externalpatch.ExternalToolError(f"{tool.short}: {early.message}")
        undone = prepare()  # the patcher is in hand: now take out what it cannot go on top of
        _code, probe = _cli(backend, tool, root, exe, "status", tag=tag)
        if probe.status == "unknown" and undone is not None:
            # The Repair undo left text of the other tool's that its record never listed (#2149).
            leftover(undone)
            _code, probe = _cli(backend, tool, root, exe, "status", tag=tag)
            if probe.status == "unknown":
                raise externalpatch.ExternalToolError(_leftover_in(undone, tool))
            externalpatch.clear_record(root, undone.id)
            _say(
                emit,
                "step",
                f"{undone.short} is closed and the Japanese text is back. Putting in the English "
                f"from {tool.short}…",
            )
        if probe.status == "wrong_build":
            raise externalpatch.ExternalToolError(_not_ready(tool, probe.message))
        if probe.status == "unknown":
            # Its own words name only "the in-game resource check": Nadare's Repair does not
            # cover the files the game downloads itself, so say what to do from here (#2147).
            backend.info(f"{tool.short}: {probe.message}")
            raise externalpatch.ExternalToolError(
                f"{tool.short} found game text it does not know: the game downloaded new files "
                "itself, or another patcher changed them, and Nadare's Repair does not cover "
                "those. Press Play, run the game's own resource check, close the game, then "
                f"choose English ({tool.short}) again. If CPDD's English is still in the game, "
                "open CPDD and choose Restore Japanese instead."
            )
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
        except externalpatch.ExternalToolCrashedAtStart:
            raise
        except BaseException:
            # Stopped part way: the page offers to apply again instead of showing it as on.
            externalpatch.mark_incomplete(root, tool.id)
            raise
        externalpatch.mark_good(tool, _cache(tool), tag)
    except externalpatch.ExternalToolCrashedAtStart as exc:
        if tag == known_good:
            raise BackendError(_setup_failed(tool, _cache(tool), tag, exc.code)) from exc
        # A headless release that cannot start is recorded; the next press picks an older
        # one, because _get_exe skips it while it is the newest (#2131).
        externalpatch.mark_crashed_at_start(tool, _cache(tool), tag, newest=tag)
        raise BackendError(
            f"{tool.short} itself failed to start: "
            f"{externalpatch.version_label(tool, tag)} crashed at start (code {exc.code}) "
            "without changing the game files. The game's files are unchanged. Press again "
            f"to use the release before it; a newer {tool.short} release may fix this."
        ) from exc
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
    root = storage.installed_root(backend)
    record = externalpatch.load_record(root, tool.id)
    if record is not None and externalpatch.state(root, record) == "undone":
        # A game update or Repair already put the Japanese files back. What is left is the record
        # and, when an earlier undo could not delete them, the files the tool added (#2669).
        _remove_created(backend, tool, root, record, record.created)
        externalpatch.clear_record(root, tool.id)
        externalpatch.drop_undone(root)
        backend.info("The game files are already Japanese; nothing to undo.")  # type: ignore[attr-defined]
        return
    if not tool.headless:
        if record is not None and externalpatch.state(root, record) in externalpatch.IN_PLACE:
            running = getattr(backend, "_game_running", None)
            if callable(running) and running():
                raise BackendError(f"Stop the game before undoing {tool.short}", 8)
            if _try_repair_restore(backend, tool, root, record):
                externalpatch.drop_undone(root)
                backend.info(
                    f"The original Japanese text is back ({tool.short}'s changes were undone)."
                )
                return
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
        root = storage.installed_root(backend)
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
    root = storage.installed_root(backend)
    record = externalpatch.load_record(root, tool.id)
    if externalpatch.state(root, record) in externalpatch.IN_PLACE:
        raise BackendError(
            f"{tool.short}'s changes are still in the game files. {tool.undo_hint} first."
        )
    externalpatch.clear_record(root, tool.id)
