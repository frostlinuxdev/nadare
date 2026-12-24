# SPDX-License-Identifier: GPL-3.0-or-later
"""``nadare patch external-*``: the opt-in third-party patch tools (kept out of ``app.py``)."""

from __future__ import annotations

import argparse
import contextlib
import sys
from typing import Any

from .core.backends import BackendError
from .core.events import Event

#: The extra ``nadare patch`` actions, after the patchspec ones.
ACTIONS = ("external-status", "external-run", "external-restore", "external-forget")

#: The operation lock each external action takes (the same as its patchspec twin).
LOCK_OPERATIONS = {
    "external-run": "apply_patch",
    "external-restore": "remove_patch",
    "external-forget": "remove_patch",
}


def policy_name(command: str, action: str | None = None) -> str:
    """The shared operation policy's name for a CLI command."""
    if command != "patch":
        return command
    # ``patch status`` only reads; apply, update and remove hold the install lock (#1866).
    return {
        "apply": "apply_patch",
        "update": "update_patch",
        "remove": "remove_patch",
        **LOCK_OPERATIONS,
    }.get(action or "", "status")


def add_patch_arguments(sp: argparse.ArgumentParser) -> None:
    """The arguments of ``nadare patch`` (#1866), including the external actions."""
    sp.add_argument("action", choices=("status", "apply", "update", "remove", *ACTIONS))
    sp.add_argument("--id", default=None, help="the patch id (default: the only one)")
    sp.add_argument("--yes", action="store_true", help="external-run: accept the notice")


def warn_if_undone(backend: Any) -> None:
    """After ``nadare update`` or ``repair``, as the window does: say when it undid a patch."""
    from .core import externalops, patchops

    patchops.warn_if_undone(backend)
    externalops.warn_if_changed(backend)


def _holder(backend: Any, tools: tuple) -> Any:
    """The tool whose edits are in the game, else the one with a record, else the first."""
    from .core import externalpatch, storage

    try:
        root = storage.installed_root(backend)
    except BackendError:
        return tools[0]
    states = {t.id: externalpatch.state(root, externalpatch.load_record(root, t.id)) for t in tools}
    for wanted in (externalpatch.IN_PLACE, ("undone",)):
        for tool in tools:
            if states[tool.id] in wanted:
                return tool
    return next((t for t in tools if t.headless), tools[0])  # only a headless one restores


def run(args: argparse.Namespace, backend: Any, name: str, printer: Any) -> int:
    """Show, run or forget a third-party tool. Running needs ``--yes`` (the tool's notice)."""
    from .core import externalops

    tools = externalops.offered(backend)
    if not tools:
        print(f"{name}: this game has no third-party patch tools", file=sys.stderr)
        return 1
    wanted = getattr(args, "id", None)
    if not wanted and args.action == "external-status":
        for each in tools:
            print(f"{name}: {externalops.status_line(backend, each)}")
        return 0
    if wanted:
        tool = next((t for t in tools if t.id == wanted), None)
    elif args.action in ("external-restore", "external-forget"):
        tool = _holder(backend, tools)  # the tool whose edits (or record) the game holds
    else:
        tool = tools[0]
    if tool is None:
        print(f"{name}: no tool called {wanted!r}", file=sys.stderr)
        return 1
    if args.action == "external-status":
        print(f"{name}: {externalops.status_line(backend, tool)}")
        return 0
    if args.action == "external-restore":
        # A headless tool's own undo (torikushiii, #2054); a windowed one is refused with its hint.
        try:
            externalops.restore(backend, tool.id)
        except BackendError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return exc.code or 1  # 8 = the game is running, as everywhere else
        printer(Event("done", f"{tool.title}: the original Japanese text is back"))
        return 0
    if args.action == "external-forget":
        try:
            externalops.forget(backend, tool.id)
        except BackendError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return 1
        printer(Event("done", f"{tool.title}: forgotten (game files untouched)"))
        return 0
    # The notice is shown on every run, so a copied ``--yes`` never skips it.
    print(f"{tool.title}\n{tool.notice}", file=sys.stderr)
    if not getattr(args, "yes", False):
        print("Run again with --yes to accept.", file=sys.stderr)
        return 2
    # externalops says how the run ended, through the backend's printer: a second line here
    # doubled it, and told a headless tool it had "closed" (b29 final review).
    externalops.run(backend, tool.id, consent=True)
    return 0


def add_update_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--remove-old-files",
        action="store_true",
        help="when both versions do not fit, delete the old game files before the "
        "download (the game cannot be played until it is done)",
    )


def update(backend: Any, args: Any, name: str) -> None:
    """``nadare update``; only ``--remove-old-files`` may delete the old version first (#2829)."""
    from .core import operation_policy  # loaded on use: app.py imports this module at start

    agreed = getattr(args, "remove_old_files", False)
    with (
        backend.removing_old_files() if agreed else contextlib.nullcontext(),
        operation_policy.preflight("update", backend, name=name, adapter="cli"),
    ):
        backend.update()
    warn_if_undone(backend)
