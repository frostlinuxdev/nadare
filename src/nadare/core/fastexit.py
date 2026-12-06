# SPDX-License-Identifier: GPL-3.0-or-later
"""Hints for a game that closes in its first seconds and leaves a known file (#1956).

"It closes" says little. Some games write a file that names the cause when they die at start
(Genshin Impact writes ``driverError.log`` on a graphics driver error). Each backend lists such
files in ``fast_exit_artifacts``; when a launch ends sooner than an entry's limit and its file is
new or newer than before the launch, the page shows the entry's hint.

The files are only looked at, never deleted: they are the game's own and may help a report.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Artifact:
    """A file a game writes when it dies at start, and what to try then."""

    #: Relative to the folder of the game's executable.
    path: str
    #: Only a run shorter than this many seconds counts.
    seconds: float
    #: Shown on the game page.
    hint: str


#: What :func:`snapshot` saw before the launch: path -> mtime in ns, or ``None`` when absent.
Snapshot = dict[str, "int | None"]


def _file(folder: Path, artifact: Artifact) -> Path | None:
    """The artifact's path, or ``None`` when it would lie outside ``folder``."""
    relative = Path(artifact.path)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return folder / relative


def _mtime(path: Path | None) -> int | None:
    """The file's mtime in ns; ``None`` for a missing path or anything but a regular file."""
    if path is None:
        return None
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None


def snapshot(folder: Path, artifacts: tuple[Artifact, ...]) -> Snapshot:
    """Record each artifact's state before the launch."""
    return {a.path: _mtime(_file(folder, a)) for a in artifacts}


def hints(
    folder: Path, artifacts: tuple[Artifact, ...], before: Snapshot, *, ran: float
) -> list[str]:
    """The hints of the artifacts this short run wrote, in table order."""
    found: list[str] = []
    for artifact in artifacts:
        if ran >= artifact.seconds:
            continue
        now = _mtime(_file(folder, artifact))
        if now is None:
            continue
        earlier = before.get(artifact.path)
        if earlier is None or now > earlier:
            found.append(artifact.hint)
    return found
