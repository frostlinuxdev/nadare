#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Update the Arch recipe from the final release's local SHA256SUMS (#1208)."""

from __future__ import annotations

import argparse
import re
import tempfile
from pathlib import Path

RECIPE = Path(__file__).resolve().parents[1] / "packaging/aur/nadare-bin"


def checksum(sums: Path, asset: str) -> str:
    matches = []
    for line in sums.read_text(encoding="utf-8").splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2 and parts[1].removeprefix("*") == asset:
            matches.append(parts[0])
    if len(matches) != 1 or not re.fullmatch("[a-fA-F0-9]{64}", matches[0]):
        raise ValueError(f"expected one SHA-256 checksum for {asset}")
    return matches[0].lower()


def update_fields(text: str, fields: dict[str, str], *, srcinfo: bool = False) -> str:
    for name, value in fields.items():
        prefix = f"\t{name} = " if srcinfo else f"{name}="
        text, count = re.subn("^" + re.escape(prefix) + ".*$", prefix + value, text, flags=re.M)
        if count != 1:
            raise ValueError(f"expected one {name} field in the recipe")
    return text


def bump(version: str, sums: Path) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?", version):
        raise ValueError("use a release version without the v prefix, such as 0.1.0b41")
    asset = f"Nadare-{version}-x86_64.AppImage"
    digest = checksum(sums, asset)
    pkg = RECIPE / "PKGBUILD"
    src = RECIPE / ".SRCINFO"
    common = {"pkgver": version, "pkgrel": "1"}
    build = update_fields(
        pkg.read_text(encoding="utf-8"), {**common, "sha256sums": f"('{digest}')"}
    )
    url = re.search(r"^url='(https://[^'\s]+)'$", build, flags=re.M)
    if not url:
        raise ValueError("missing upstream URL in PKGBUILD")
    metadata = update_fields(
        src.read_text(encoding="utf-8"),
        {
            **common,
            "provides": f"nadare={version}",
            "noextract": asset,
            "source": f"{asset}::{url[1]}/releases/download/v{version}/{asset}",
            "sha256sums": digest,
        },
        srcinfo=True,
    )
    # Validate and stage both files before replacing either one.
    with tempfile.TemporaryDirectory(dir=RECIPE) as temp:
        staged = Path(temp)
        for path, data in ((pkg, build), (src, metadata)):
            (staged / path.name).write_text(data, encoding="utf-8")
        for path in (pkg, src):
            (staged / path.name).replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", metavar="VERSION")
    parser.add_argument("sums", type=Path, metavar="SHA256SUMS")
    args = parser.parse_args()
    try:
        bump(args.version, args.sums)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
