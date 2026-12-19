# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt-in comparison of Endfield storage before and after Play (#2466).

Keep metadata in memory for one run. Only fixed area names, counts, newest write times and prefix
identity reach the log. Never open a game file or enumerate through links.
"""

from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import prefixowner

_AREAS = ("user.reg", "system.reg", "ProgramData", "Local", "LocalLow", "Roaming", "install")
_MAX_ENTRIES = 30_000
_MAX_SECONDS = 2.0


@dataclass
class Snapshot:
    files: dict[str, dict[Path, tuple[int, ...]]] = field(
        default_factory=lambda: {area: {} for area in _AREAS}
    )
    layout: str = "plain"
    identity: str = "unknown"
    partial: bool = False

    def changes(self, after: Snapshot) -> str:
        def summary(files: dict[Path, tuple[int, ...]]) -> str:
            newest = max((entry[-1] for entry in files.values()), default=0)
            return f"{len(files)}@{newest}"

        counts = []
        times = []
        for area, old in self.files.items():
            new = after.files[area]
            count = sum(old.get(path) != new.get(path) for path in old.keys() | new.keys())
            counts.append(f"{area}={count}")
            times.append(f"{area}={summary(old)}->{summary(new)}")
        status = "partial" if self.partial or after.partial else "complete"
        return (
            f"Endfield storage: package={prefixowner.install_kind()} "
            f"layout={self.layout}->{after.layout} prefix={self.identity}->{after.identity} "
            f"changed files ({status}): {' '.join(counts)} "
            f"files@newest_ns: {' '.join(times)}"
        )


def snapshot(prefix: Path, install: Path) -> Snapshot:
    result = Snapshot()
    deadline = time.monotonic() + _MAX_SECONDS
    remaining = _MAX_ENTRIES

    def inspect(path: Path) -> os.stat_result | None:
        try:
            return path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            result.partial = True
            return None

    def directory(path: Path) -> bool:
        info = inspect(path)
        return info is not None and stat.S_ISDIR(info.st_mode)

    def visit(path: Path, area: str, depth: int = 0) -> None:
        nonlocal remaining
        if remaining <= 0 or depth > 20 or time.monotonic() > deadline:
            result.partial = True
            remaining = 0
            return
        remaining -= 1
        info = inspect(path)
        if info is None:
            return
        if stat.S_ISREG(info.st_mode):
            result.files[area][path] = (
                info.st_dev, info.st_ino, info.st_uid, info.st_size, info.st_mtime_ns
            )
        elif stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        visit(path / entry.name, area, depth + 1)
                        if not remaining:
                            break
            except OSError:
                result.partial = True

    pfx = prefix / "pfx"
    root = prefix
    if directory(pfx):
        result.layout = "separate"
        root = pfx
    elif pfx.is_symlink():
        try:
            if pfx.readlink() == Path("."):
                result.layout = "shared"
            else:
                result.layout = "linked"
                result.partial = True
        except OSError:
            result.partial = True
    info = inspect(root)
    if info is not None:
        result.identity = f"{info.st_dev}/{info.st_ino}"
    visit(root / "user.reg", "user.reg")
    visit(root / "system.reg", "system.reg")
    drive = root / "drive_c"
    users = drive / "users"
    if directory(drive):
        visit(drive / "ProgramData", "ProgramData")
        if directory(users):
            try:
                with os.scandir(users) as entries:
                    for index, entry in enumerate(entries):
                        if index >= 32 or not remaining:
                            result.partial = True
                            break
                        app = users / entry.name / "AppData"
                        if entry.is_dir(follow_symlinks=False) and directory(app):
                            for area in ("Local", "LocalLow", "Roaming"):
                                visit(app / area, area)
            except OSError:
                result.partial = True
    visit(install, "install")
    return result
