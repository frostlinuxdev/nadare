# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""``python -m nadare`` entry point.

The argument parser lives in :func:`nadare.app.build_parser`; this module is the
thin, importable entry that package metadata and ``python -m`` call. Run
``nadare --help`` for the subcommands (list, status, install, update, login,
launch, stop, verify).
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from .app import build_parser, run_cli
from .core import imagecodec


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code."""
    try:
        return run_cli(argv)
    finally:
        # As the GUI does: the cover migration's thread may still be inside Qt image code, and
        # Python finalising under it crashes the process after its work is done (#1062).
        imagecodec.close()


__all__ = ["main", "build_parser"]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
