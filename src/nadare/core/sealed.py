# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Secrets sealed by ``systemd-creds --user``: readable only by this user on this machine (#2279).

In Steam's Gaming Mode the keyring is locked or not running, and its unlock prompt never shows
under gamescope, so a login kept only there is lost. A sealed copy opens without a prompt. The
key is systemd's host key (and the TPM where there is one), and the credential is bound to the
user's id and to a name derived from the account, so the file is useless anywhere else.

The secret goes in on stdin and comes back on stdout, never in an argument. Inside the Flatpak
the tool runs on the host. Without ``systemd-creds --user`` (systemd older than 256) nothing is
sealed and callers carry on with the keyring alone.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from pathlib import Path

from . import atomicfile, paths

log = logging.getLogger(__name__)

TIMEOUT = 20.0
SUFFIX = ".cred"

_run = subprocess.run


def folder() -> Path:
    return paths.data_dir() / "sealed"


def credential_name(account: str) -> str:
    """The name the credential is bound to: one per account, safe as a file name."""
    return "nadare-" + hashlib.sha256(account.encode("utf-8")).hexdigest()[:40]


def file_name(account: str) -> str:
    return credential_name(account) + SUFFIX


def path_for(account: str) -> Path:
    return folder() / file_name(account)


def _creds(verb: str, account: str, data: str) -> str | None:
    # Not at import time: these pull in much of the core, and the keyring store imports this.
    from . import process, sandbox

    argv = sandbox.host_argv(
        ["systemd-creds", "--user", verb, f"--name={credential_name(account)}", "-", "-"]
    )
    try:
        result = _run(
            argv,
            input=data,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
            env=process.child_environ(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("systemd-creds %s unavailable: %s", verb, type(exc).__name__)
        return None
    if result.returncode != 0 or not result.stdout:
        log.info("systemd-creds %s failed (exit %s)", verb, result.returncode)
        return None
    return result.stdout


#: Whether this machine can seal; probed once, on first need (None: not probed yet).
_available: bool | None = None


def available() -> bool:
    """Whether ``systemd-creds --user`` works here. Seals a throwaway value once and remembers."""
    global _available
    if _available is None:
        _available = _creds("encrypt", "probe", "probe") is not None
    return _available


def seal(account: str, secret: str) -> bool:
    """Keep ``secret`` sealed for ``account``; False when this machine cannot seal."""
    blob = _creds("encrypt", account, secret)
    if blob is None:
        return False
    try:
        atomicfile.write(path_for(account), blob, mode=0o600, make_parent=True)
    except OSError as exc:
        log.info("cannot keep the sealed copy: %s", type(exc).__name__)
        return False
    return True


def unseal(account: str) -> str | None:
    """The secret sealed for ``account``, or None (nothing sealed, or it does not open here)."""
    try:
        blob = path_for(account).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.info("cannot read the sealed copy: %s", type(exc).__name__)
        return None
    return _creds("decrypt", account, blob)


def remove(account: str) -> None:
    """Delete the sealed copy; an error other than "already gone" is raised."""
    path_for(account).unlink(missing_ok=True)
