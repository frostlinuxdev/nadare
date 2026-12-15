# SPDX-License-Identifier: GPL-3.0-or-later
"""The top of the repository holds only what a visitor or a tool needs there.

Contributor and policy documents live in docs/ or .github/ (GitHub still shows
.github/CONTRIBUTING.md and .github/SECURITY.md on the repository page).
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)\s]*)?\)")

ALLOWED_FILES = {
    ".gitignore",
    "LICENSE",
    "README.md",
    "TESTING.md",  # internal tree only
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
    "uv.lock",
}

MOVED = {
    "ARCHITECTURE.md": "docs/ARCHITECTURE.md",
    "CONTRIBUTORS.md": "docs/CONTRIBUTORS.md",
    "PRIVACY.md": "docs/PRIVACY.md",
    "CONTRIBUTING.md": ".github/CONTRIBUTING.md",
    "SECURITY.md": ".github/SECURITY.md",
}


def _tracked_root_files() -> set[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return {line for line in out.splitlines() if "/" not in line}


def test_only_the_expected_files_sit_at_the_top():
    extra = _tracked_root_files() - ALLOWED_FILES
    assert not extra, f"move these out of the repository root: {sorted(extra)}"


def test_moved_documents_are_in_their_new_place():
    for old, new in MOVED.items():
        assert not (ROOT / old).exists(), old
        assert (ROOT / new).is_file(), new


def test_the_old_roadmap_is_gone():
    assert not (ROOT / "PLAN.md").exists()


def test_ruff_settings_live_in_pyproject():
    assert not (ROOT / "ruff.toml").exists()
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "[tool.ruff]" in text
    assert "line-length = 100" in text


def test_every_relative_link_in_the_docs_resolves():
    out = subprocess.run(
        ["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    broken = []
    for rel in out:
        if rel.startswith(("docs/test-reports/", "research/")):
            continue  # dated notes keep the paths of their day
        path = ROOT / rel
        for target in LINK.findall(path.read_text(encoding="utf-8")):
            if "://" in target or target.startswith(("mailto:", "/")):
                continue
            if not (path.parent / target).exists():
                broken.append(f"{rel} -> {target}")
    assert not broken, broken
