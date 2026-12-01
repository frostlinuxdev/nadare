# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The open-file limit games inherit, and whether the kernel offers ntsync (#1945).

Wine's esync keeps one file descriptor per sync object. With the common soft limit of 1024 a
game can run out and crash, so Nadare raises its own soft ``RLIMIT_NOFILE`` to the hard limit
at startup; every process it starts inherits that. ``/dev/ntsync`` (Linux 6.14+) replaces
esync and fsync in Proton builds that support it.
"""

from __future__ import annotations

import logging
import os
import resource

log = logging.getLogger(__name__)

NTSYNC = "/dev/ntsync"
#: Used when the hard limit is unlimited; some programs misbehave with a huge soft limit.
CAP = 524288
#: Below this esync can run out of descriptors (the limit esync's documentation recommends).
LOW = 524288


def raise_nofile() -> tuple[int, int]:
    """Raise the soft open-file limit to the hard one; never raises.

    Returns (soft limit before, soft limit after).
    """
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError) as exc:
        log.debug("cannot read the open file limit: %s", exc)
        return (0, 0)
    target = CAP if hard == resource.RLIM_INFINITY else hard
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError) as exc:
            log.debug("cannot raise the open file limit to %s: %s", target, exc)
            return (soft, soft)
        log.debug("open file limit raised from %s to %s", soft, target)
        return (soft, target)
    return (soft, soft)


def nofile_line() -> str:
    """The doctor's line for the open-file limit this process (and its games) has."""
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return "open file limit: unknown"
    if soft != resource.RLIM_INFINITY and soft < LOW:
        return (
            f"open file limit: {soft} (low: games using esync can run out; raise the hard "
            "limit for your user, e.g. DefaultLimitNOFILE in systemd)"
        )
    return f"open file limit: {soft}"


def ntsync_line() -> str:
    """The doctor's line for /dev/ntsync."""
    if not os.path.exists(NTSYNC):
        return (
            "ntsync: not available (Linux 6.14+ with the ntsync module; "
            "Proton falls back to esync/fsync)"
        )
    if not os.access(NTSYNC, os.R_OK | os.W_OK):
        return "ntsync: /dev/ntsync exists but this user lacks permission to open it"
    return "ntsync: /dev/ntsync available"


__all__ = ["CAP", "LOW", "NTSYNC", "nofile_line", "ntsync_line", "raise_nofile"]
