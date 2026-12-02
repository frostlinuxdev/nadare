# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Tower of Fantasy's public Windows file list and content-addressed objects."""

from __future__ import annotations

from dataclasses import replace
from pathlib import PureWindowsPath

from .. import directdl
from . import Fetch, NoAnswer, default_fetch, host_fetch, nte

ROOT = "https://htkrydpatch1.wmupd.com/clientRes/OBPC_2_5"
#: The patcher serves the same config and patches from its second host (#1972).
MIRROR = "https://htkrydpatch2.wmupd.com/clientRes/OBPC_2_5"
CONFIG_PATH = "/Version/Windows/config.xml"
CONFIG_URL = ROOT + CONFIG_PATH
EXE = "Client/WindowsNoEditor/Hotta/Binaries/Win64/QRSL.exe"
#: The key the patcher seals its containers with, the same for every ToF install.
APP_ID = "1000129"


def roots() -> tuple[str, ...]:
    """The hosts to try, the primary first (#1972)."""
    return (ROOT, MIRROR)


def plan_from_xml(
    xml: str, version: str, installed_size: int, root: str = ROOT, *, patches: str | None = None
) -> directdl.Plan:
    """Reuse the patcher file and Pak parser; check the shape, not the published total.

    ``installed_size`` is ``config.xml``'s ``ResSize``. Publisher totals are approximate
    (the same patcher format was one file short on R1999), so a difference is not a reason
    to refuse an otherwise valid manifest: the plan's own sum is the install size hint.
    ``root`` is the host the manifest came from: its URLs are the ones to download.
    ``patches`` is the decoded ``lastdiff.bin`` that came in the same zip (#1961).
    """
    plan = replace(
        nte.plan_from_xml(xml, root, version, patches=patches), game_tag="tof", exe=EXE
    )
    paths: set[str] = set()
    total = 0
    for item in (*plan.files, *(m for a in plan.archives for m in a.members)):
        if PureWindowsPath(item.path).drive:
            raise directdl.DirectError(f"install path has a drive: {item.path}")
        key = item.path.casefold()  # Windows paths: one file whatever the case
        if key in paths:
            raise directdl.DirectError(f"duplicate install path: {item.path}")
        paths.add(key)
        total += item.size
    pak_names: set[str] = set()
    for archive in plan.archives:
        if archive.name.casefold() in pak_names:
            raise directdl.DirectError(f"duplicate Pak: {archive.name}")
        pak_names.add(archive.name.casefold())
        for member in archive.members:
            if member.offset + member.size > archive.source.size:
                raise directdl.DirectError(f"Pak entry exceeds its object: {member.path}")
    if not paths:
        raise directdl.DirectError("the manifest lists no files")
    if EXE.casefold() not in paths:
        raise directdl.DirectError(f"the manifest does not install {EXE}")
    return replace(plan, extra={**plan.extra, "installed_size": total})


def resolve(fetch: Fetch | None = None) -> directdl.Plan:
    """Fetch the current full manifest, ignoring patch lists and lastdiff."""
    fetch = fetch or default_fetch
    errors: list[directdl.DirectError] = []
    for root in roots():
        try:
            return _plan_at(fetch, root)
        except NoAnswer as exc:
            errors.append(exc.error)
    # No host answered: the first failure, as a single-host resolve would report it.
    raise errors[0]


def _plan_at(fetch: Fetch, root: str) -> directdl.Plan:
    """The plan from ``root``; raises ``NoAnswer`` when that host does not answer."""
    config = nte._xml(host_fetch(fetch, root + CONFIG_PATH), "Tower of Fantasy config")
    version = nte._text(config, "ResVersion")
    if not nte._VERSION.fullmatch(version):
        raise directdl.DirectError("config has an invalid ResVersion")
    installed_size = nte._int(nte._text(config, "ResSize"), "ResSize")
    data = host_fetch(fetch, f"{root}/Version/Windows/version/{version}/ResList.bin.zip")
    if not isinstance(data, bytes):
        raise directdl.DirectError("ResList.bin.zip is not bytes")
    container, patch_list = nte._manifest_zip(data, "ResList.bin.zip")
    try:
        patches = (
            nte.decode_container(patch_list, APP_ID) if patch_list is not None else None
        )
    except directdl.DirectError:
        patches = None  # a damaged patch list only means whole objects (#1961)
    xml = nte.decode_container(container, APP_ID)
    return plan_from_xml(xml, version, installed_size, root, patches=patches)
