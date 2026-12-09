#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Build a backup ``external/<tool.id>.json`` body from a GitHub release list (#2329).

A maintainer runs this to build the unsigned JSON body for an external patcher's
backup index document, then signs it manually with Nadare's release key and
publishes it to the index repository. This script NEVER signs and NEVER publishes
anything.

Format (``format: 1``, see :mod:`nadare.core.externalindex`)::

    {
      "format": 1,
      "tool": "cpdd-en",
      "repo": "Lani27/azur-promilia-english-patch",
      "generated_at": "2026-12-07T00:00:00Z",
      "releases": [
        {
          "tag": "patcher-v0.6.30",
          "file": "AzurPromiliaEnglish.exe",
          "url": "https://github.com/Lani27/azur-promilia-english-patch/releases/download/patcher-v0.6.30/AzurPromiliaEnglish.exe",
          "sha256": "<64 lowercase hex digits>"
        }
      ]
    }

Examples::

    python scripts/make_external_index.py --tool cpdd-en -o external/cpdd-en.json
    python scripts/make_external_index.py --tool torikushiii-en -o external/torikushiii-en.json
    python scripts/make_external_index.py --tool cpdd-en --input releases.json \\
        --sums-dir ./sums -o external/cpdd-en.json
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
_SRC = str(REPO / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from nadare.core import download, externalindex, externalpatch, releasesig  # noqa: E402


class GeneratorError(ValueError):
    """Inputs or upstream data could not build a valid external index document."""


def _default_get_releases(tool: externalpatch.ExternalTool) -> list[dict[str, Any]]:
    url = f"https://api.github.com/repos/{tool.repo}/releases?per_page=30"
    data = download.fetch_json(url, redirect_allowed=externalpatch._github_only)
    if not isinstance(data, list):
        raise GeneratorError("GitHub releases response was not a JSON list")
    return data


def _default_get_text(url: str) -> str:
    return download.http_get(url, redirect_allowed=externalpatch._github_only).decode(
        "utf-8", "replace"
    )


def build_document(
    tool: externalpatch.ExternalTool,
    raw_releases: list[dict[str, Any]],
    *,
    limit: int = 10,
    get_text: Callable[[str], str] = _default_get_text,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Turn a GitHub releases API list into a validated ``external/<tool.id>.json`` dict."""
    if limit < 1:
        raise GeneratorError("--limit must be at least 1")
    usable = externalpatch.usable_releases(raw_releases, tool)[:limit]
    if not usable:
        raise GeneratorError(f"no usable releases found for {tool.id}")

    entries: list[dict[str, str]] = []
    for release in usable:
        filename = externalindex.expected_asset_name(tool, release.tag)
        if tool.zip_asset:
            sha = release.sha256.lower()
        else:
            sums_text = get_text(release.sums_url)
            sha = externalpatch.parse_sums(sums_text, tool.exe_asset)
        entries.append(
            {
                "tag": release.tag,
                "file": filename,
                "url": release.exe_url,
                "sha256": sha,
            }
        )

    doc: dict[str, Any] = {
        "format": externalindex.FORMAT_VERSION,
        "tool": tool.id,
        "repo": tool.repo,
        "generated_at": generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "releases": entries,
    }
    externalindex.validate_document(doc, tool)
    return doc


def write_body(path: Path, body: dict[str, Any]) -> None:
    """Replace ``path`` atomically so a failed run leaves any old file untouched."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(body, indent=2) + "\n"
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _sums_from_dir(sums_dir: Path) -> Callable[[str], str]:
    def reader(url: str) -> str:
        # URL shape: https://github.com/<o>/<r>/releases/download/<tag>/SHA256SUMS.txt
        parts = url.rstrip("/").split("/")
        tag = parts[-2] if len(parts) >= 2 else ""
        for candidate in (sums_dir / f"{tag}.txt", sums_dir / tag / "SHA256SUMS.txt"):
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        raise GeneratorError(f"missing local checksum file for {tag} in {sums_dir}")

    return reader


def parser() -> argparse.ArgumentParser:
    tool_ids = [t.id for t in externalpatch.TOOLS]
    p = argparse.ArgumentParser(
        description="Write an external/<tool>.json backup body; signing and publishing stay manual."
    )
    p.add_argument("--tool", required=True, choices=tool_ids, help="external tool id")
    p.add_argument("--limit", type=int, default=10, help="max usable releases to keep (default 10)")
    p.add_argument(
        "--input",
        default="",
        help="read GitHub releases JSON from a local file instead of the network",
    )
    p.add_argument(
        "--sums-dir",
        default="",
        help="read <tag>.txt (or <tag>/SHA256SUMS.txt) checksum files locally",
    )
    p.add_argument("-o", "--output", required=True, help="file to write (the JSON body)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    tool = externalpatch.tool_by_id(args.tool)
    if tool is None:
        print(f"make_external_index: unknown tool {args.tool!r}", file=sys.stderr)
        return 2
    try:
        if args.input:
            raw = json.loads(Path(args.input).expanduser().read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise GeneratorError("--input must be a JSON list")
        else:
            raw = _default_get_releases(tool)
        get_text = (
            _sums_from_dir(Path(args.sums_dir).expanduser())
            if args.sums_dir
            else _default_get_text
        )
        doc = build_document(tool, raw, limit=args.limit, get_text=get_text)
    except (
        GeneratorError,
        externalpatch.ExternalToolError,
        download.DownloadError,
        OSError,
        ValueError,
    ) as exc:
        print(f"make_external_index: {exc}", file=sys.stderr)
        return 2
    output = Path(args.output).expanduser()
    write_body(output, doc)
    print(f"wrote {output} ({len(doc['releases'])} releases for {tool.id})")
    print("This script signs and publishes nothing. Sign the body by hand with the release key")
    print(f"({releasesig.RELEASE_KEY.fingerprint}):")
    print(
        "  gpg --armor --detach-sign "
        f"--local-user {releasesig.RELEASE_KEY.fingerprint} "
        f"--output {shlex.quote(str(output) + '.asc')} {shlex.quote(str(output))}"
    )
    print("Then copy both files to external/ in the index repository when a maintainer approves.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
