#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Write, sign and check the index's ``sources.json`` (#2841).

When Kuro moves the index of Wuthering Waves or Punishing: Gray Raven, this file points Nadare's
existing readers at the new address without a release. Nadare ignores a file or row it does not
accept and only logs it, so nothing is written here that it would ignore, or that does not give
an install plan today::

    python scripts/sources.py set ../nadare-index/sources.json --game wuwa \\
        --reader kuro-bundle --url https://prod-alicdn-gamestarter.kurogame.com/launcher/game/...
    python scripts/sources.py remove ../nadare-index/sources.json wuwa
    python scripts/sources.py check ../nadare-index/sources.json

``set`` and ``remove`` sign with the release key through gpg, which asks for its passphrase.
Committing and pushing the index is left to the caller. Exit status: 0 = fine, 1 = an error,
nothing written.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

from nadare.core import atomicfile, releasesig
from nadare.core.sources import overrides, pgr, wuwa

GAMES = {"pgr": pgr, "wuwa": wuwa}


class ToolError(Exception):
    """Why nothing was written."""


def gpg_sign(body: bytes) -> str:
    result = subprocess.run(
        ["gpg", "--armor", "--detach-sign", "--local-user", releasesig.RELEASE_KEY.fingerprint],
        input=body,
        stdout=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        raise ToolError("gpg did not sign the file")
    return result.stdout.decode("ascii")


def resolves(game: str, source: overrides.Source) -> str:
    """The version Nadare's own reader finds through ``source``."""
    with mock.patch.object(overrides, "lookup", lambda _game: source):
        return str(GAMES[game].resolve().version)


def _checked(game: str, row: object) -> str:
    source = overrides.read_row(row) if game in GAMES else None
    if source is None:
        raise ToolError(f"{game}: Nadare would ignore this row (game, reader, address or key)")
    try:
        version = resolves(game, source)
    except Exception as exc:  # noqa: BLE001 - whatever a reader raises, players would get it too
        raise ToolError(f"{game}: {source.url} gives no install plan: {exc}") from exc
    return f"{game}: {source.reader} {source.url} gives version {version}"


def _load(path: Path) -> dict:
    """The signed rows in ``path``; a file changed after signing is refused."""
    try:
        return overrides.verified(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, releasesig.SignatureError) as exc:
        raise ToolError(f"{path} is not a signed sources file: {exc or 'wrong shape'}") from exc


def _write(path: Path, sources: dict) -> None:
    body = json.dumps({"version": 1, "sources": sources}, indent=2, sort_keys=True) + "\n"
    envelope = {"body": body, "signature": gpg_sign(body.encode())}
    try:
        overrides.verified(envelope)
    except (ValueError, releasesig.SignatureError) as exc:
        raise ToolError(f"Nadare would refuse the signature: {exc}") from exc
    atomicfile.write(path, (json.dumps(envelope, indent=2) + "\n").encode())
    print(f"wrote {path} ({', '.join(sorted(sources)) or 'no overrides'})")


def _run(args: argparse.Namespace) -> None:
    if args.command == "check":
        for game, row in sorted(_load(args.file).items()):
            print(_checked(game, row))
        return
    sources = _load(args.file) if args.file.exists() else {}
    if args.command == "remove":
        if args.game not in sources:
            raise ToolError(f"no override for {args.game}")
        del sources[args.game]
    else:
        row = {"reader": args.reader, "url": args.url}
        if args.key is not None:
            row["key"] = args.key
        print(_checked(args.game, row))
        sources[args.game] = row
    _write(args.file, sources)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_set = sub.add_parser("set", help="add or replace one game's override, then sign")
    p_set.add_argument("file", type=Path)
    p_set.add_argument("--game", required=True, choices=sorted(GAMES))
    p_set.add_argument("--reader", required=True, choices=overrides.READERS)
    p_set.add_argument("--url", required=True, help="may hold {key} once, filled from --key")
    p_set.add_argument("--key", help="letters and digits, for {key} in the address")
    p_remove = sub.add_parser("remove", help="remove one game's override, then sign")
    p_remove.add_argument("file", type=Path)
    p_remove.add_argument("game")
    p_check = sub.add_parser("check", help="check the signature and that every address works")
    p_check.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        _run(args)
    except (ToolError, OSError) as exc:
        written = "" if args.command == "check" else "; nothing written"
        print(f"error: {exc}{written}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
