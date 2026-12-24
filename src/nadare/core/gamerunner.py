# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The runner build one game needs, when the signed ``runners.json`` names one (#2609).

:mod:`runnerindex` checks the file; this module says what an entry means for one profile. The
family is always chosen first (Steam Deck mode, a game's own default, a family id in the
profile), and only the entry for that family counts: an entry picks a build, never a family.
An entry with ``needs_family`` only makes Play ask the player to switch.

Play, Settings, the report and the background download all ask here, so they agree. Callers pass
``**pin_args(profile, family)`` to the :mod:`runners` functions: empty for almost every game.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import Any

from . import runnerindex, runners
from .gameversion import base_version, version_older


def _installed_version(profile: Mapping[str, Any]) -> str | None:
    from . import gamefinder, location  # gamefinder imports much of core

    install = location._setting(profile, "install_dir")
    prefix = location._setting(profile, "prefix") or location._setting(profile, "wineprefix")
    return gamefinder._read_version(
        Path(install).expanduser() if install else None,
        Path(prefix).expanduser() if prefix else None,
        str(profile.get("backend") or ""),
    )


def _applies(profile: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Whether the installed game has reached the entry's ``from_version``."""
    limit = row.get("from_version")
    if limit is None:
        return True
    version = _installed_version(profile)
    # A version nobody can read does not meet the limit: the game stays on the family's pin.
    return base_version(version) is not None and not version_older(version, limit)


def spec_for(profile: Mapping[str, Any], family: str) -> runners.RunnerSpec | None:
    """This game's own build of ``family``, or ``None`` when it uses the family's pin."""
    found = runnerindex.game_entry(profile.get("backend"), family)
    return found[0] if found and _applies(profile, found[1]) else None


def pin_args(profile: Mapping[str, Any], family: str) -> dict[str, runners.RunnerSpec]:
    """``{"pin": spec}`` for a game with its own build, else ``{}``."""
    spec = spec_for(profile, family)
    return {"pin": spec} if spec else {}


def tag_for(profile: Mapping[str, Any], family: str) -> str | None:
    """The tag this game uses when it follows ``family``."""
    spec = spec_for(profile, family)
    return spec.tested[0] if spec and spec.tested else runners.pinned_tag(family)


def installed_for_kind(kind: object, family: str) -> Path | None:
    """The installed build an entry names for ``kind``, whatever the game's version: cleanup
    must not delete a build the game needs after its next update."""
    found = runnerindex.game_entry(kind, family)
    return runners.installed_pinned(family, pin=found[0]) if found else None


def needs_newer(profile: Mapping[str, Any]) -> tuple[str, str] | None:
    """``(build, tag)`` when the player fixed this game to a build older than it needs.

    Only for an entry that asks for a newer build; a ``hold`` says nothing about a chosen one.
    The entry still counts after the family's pin has caught up with it: a fixed build has not.
    """
    build = runners._named_build(profile)
    family = runners.runner_family(build) if build else None
    if not build or not family:
        return None
    row = runnerindex.game_rows().get(str(profile.get("backend") or ""), {}).get(family)
    if not row or row.get("hold") or not runners.older_than(build, row["tag"]):
        return None
    return (build, row["tag"]) if _applies(profile, row) else None


def needs_family(
    profile: Mapping[str, Any], settings: Mapping[str, Any] | None = None
) -> tuple[str, str, str] | None:
    """``(runner in use, family, tag)`` when this game needs another family than it runs on.

    Only for an entry with ``needs_family``. A family with an entry of its own is good enough,
    and a build whose family nobody can read is left alone. ``settings`` (the global config)
    says whether Steam Deck mode picks the family.
    """
    build = runners._named_build(profile)
    used = runners.runner_family(build) if build else runners._wanted_family(profile, settings)
    rows = runnerindex.game_rows().get(str(profile.get("backend") or ""), {})
    if not used or used in rows:
        return None
    for family, row in sorted(rows.items()):
        if row.get("needs_family") and _applies(profile, row):
            tag = tag_for(profile, family) or row["tag"]
            return (build or runners.RUNNERS[used].name, family, tag)
    return None


def needs_newer_note(
    profile: Mapping[str, Any], settings: Mapping[str, Any] | None = None
) -> str:
    """The launch log's words for :func:`needs_newer` and :func:`needs_family`; empty when the
    runner suits the game."""
    behind = needs_newer(profile)
    if behind:
        return f" (older than {behind[1]}, which this game needs)"
    other = needs_family(profile, settings)
    return f" (this game needs {other[2]})" if other else ""


def tested_kinds(path: Path) -> list[str]:
    """The games whose signed entry names the installed build at ``path``."""
    family = runners.runner_family(path)
    return sorted(
        kind
        for kind, rows in runnerindex.game_rows().items()
        if family in rows and runners.matches_tag(path.name, rows[family]["tag"])
    )


def follow_default(
    profile: MutableMapping[str, Any], family: str, settings: Mapping[str, Any] | None
) -> None:
    """Make ``profile`` follow the tested build of ``family`` instead of a fixed one."""
    extra = profile.get("extra")
    for keys in (profile, extra):
        if isinstance(keys, MutableMapping):
            for key in ("runner", "proton_runner", "wine_binary"):
                keys.pop(key, None)
    if runners._wanted_family(profile, settings) != family:
        profile["runner"] = family


def prefetch_specs(
    profiles: Mapping[str, Mapping[str, Any]], *, settings: Mapping[str, Any] | None = None
) -> list[runners.RunnerSpec]:
    """Per-game builds a next Play needs that are not installed (see
    :func:`runners.prefetch_families`, whose rule about fresh setups applies here too)."""
    wanted: dict[tuple[str, str], runners.RunnerSpec] = {}
    for profile in profiles.values():
        family = runners._wanted_family(profile, settings)
        spec = spec_for(profile, family) if family else None
        if family and spec and spec.tested:
            wanted.setdefault((family, spec.tested[0]), spec)
    return [
        spec
        for (family, _tag), spec in wanted.items()
        if runners.installed_pinned(family, pin=spec) is None
        and runners.installed_family(family) is not None
    ]
