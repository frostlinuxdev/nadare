# SPDX-License-Identifier: GPL-3.0-or-later
"""The index refresher must recover from a generated commit whose push failed."""

from __future__ import annotations

import subprocess
from pathlib import Path

HELPER = Path(__file__).parents[1] / "scripts" / "index_git.sh"
ENV_ID = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *ENV_ID, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _sh(func: str, repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f'source "{HELPER}"; {func} "{repo}"'],
        check=False,
        capture_output=True,
        text=True,
    )


def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    a, b = tmp_path / "a", tmp_path / "b"
    subprocess.run(["git", "clone", "-q", str(origin), str(a)], check=True)
    (a / "one.txt").write_text("1\n")
    _git(a, "add", ".")
    _git(a, "commit", "-qm", "init")
    _git(a, "push", "-q", "origin", "HEAD:main")
    subprocess.run(["git", "clone", "-q", str(origin), str(b)], check=True)
    for repo in (a, b):
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.invalid")
    return origin, a, b


def test_pull_rebases_a_local_generated_commit_onto_newer_origin(tmp_path):
    origin, a, b = _setup(tmp_path)
    (b / "gen.json").write_text("{}\n")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "generated")
    (a / "other.txt").write_text("x\n")
    _git(a, "add", ".")
    _git(a, "commit", "-qm", "ci")
    _git(a, "push", "-q", "origin", "HEAD:main")

    result = _sh("index_pull", b)

    assert result.returncode == 0, result.stderr
    assert (b / "other.txt").exists() and (b / "gen.json").exists()
    assert _git(b, "status", "--porcelain") == ""


def _conflict(a: Path, b: Path) -> str:
    (b / "one.txt").write_text("mine\n")
    _git(b, "commit", "-qam", "generated")
    mine = _git(b, "rev-parse", "HEAD")
    (a / "one.txt").write_text("theirs\n")
    _git(a, "commit", "-qam", "ci")
    _git(a, "push", "-q", "origin", "HEAD:main")
    return mine


def test_a_conflicting_generated_commit_is_set_aside_not_left_to_wedge(tmp_path):
    """Audit 11-30 P14 F4: the conflict used to abort and fail on every later run, forever."""
    origin, a, b = _setup(tmp_path)
    mine = _conflict(a, b)

    result = _sh("index_pull", b)

    assert result.returncode == 0, result.stderr
    assert "refs/nadare-dropped/" in result.stderr
    assert not (b / ".git" / "rebase-merge").exists()
    assert not (b / ".git" / "rebase-apply").exists()
    assert (b / "one.txt").read_text() == "theirs\n"
    assert _git(b, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")
    kept = _git(b, "for-each-ref", "--format=%(objectname)", "refs/nadare-dropped/")
    assert kept == mine  # nothing is lost
    assert _sh("index_pull", b).returncode == 0  # and the next run is fine too


def test_a_pull_that_fails_without_a_conflict_still_fails_and_keeps_the_commit(tmp_path):
    origin, a, b = _setup(tmp_path)
    (b / "gen.json").write_text("{}\n")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "generated")
    mine = _git(b, "rev-parse", "HEAD")
    _git(b, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    result = _sh("index_pull", b)

    assert result.returncode != 0
    assert _git(b, "rev-parse", "HEAD") == mine
    assert _git(b, "for-each-ref", "refs/nadare-dropped/") == ""


def test_a_push_that_had_to_set_its_commit_aside_reports_failure(tmp_path):
    origin, a, b = _setup(tmp_path)
    _conflict(a, b)

    result = _sh("index_push", b)

    assert result.returncode != 0  # this run published nothing: the heartbeat must see it
    assert _git(origin, "show", "main:one.txt") == "theirs"
    assert _sh("index_push_pending", b).returncode == 0  # the next run starts clean


def test_push_retries_once_after_rebasing_when_origin_moved(tmp_path):
    origin, a, b = _setup(tmp_path)
    (b / "gen.json").write_text("{}\n")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "generated")
    (a / "other.txt").write_text("x\n")
    _git(a, "add", ".")
    _git(a, "commit", "-qm", "ci")
    _git(a, "push", "-q", "origin", "HEAD:main")

    result = _sh("index_push", b)

    assert result.returncode == 0, result.stderr
    assert _git(origin, "ls-tree", "--name-only", "main").split() == [
        "gen.json",
        "one.txt",
        "other.txt",
    ]


def test_a_commit_left_unpushed_by_an_earlier_failure_is_pushed_on_a_later_quiet_run(tmp_path):
    """#920: an unchanged run used to report healthy with the generated commit still local."""
    origin, a, b = _setup(tmp_path)
    (b / "gen.json").write_text("{}\n")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "generated")  # its push failed earlier
    assert _git(origin, "rev-parse", "main") != _git(b, "rev-parse", "HEAD")

    result = _sh("index_push_pending", b)

    assert result.returncode == 0, result.stderr
    assert _git(origin, "rev-parse", "main") == _git(b, "rev-parse", "HEAD")


def test_nothing_pending_is_not_an_error_and_pushes_nothing(tmp_path):
    origin, a, b = _setup(tmp_path)
    before = _git(origin, "rev-parse", "main")
    assert _sh("index_push_pending", b).returncode == 0
    assert _git(origin, "rev-parse", "main") == before


def test_a_pending_commit_that_still_cannot_be_pushed_fails_the_run(tmp_path):
    origin, a, b = _setup(tmp_path)
    (b / "gen.json").write_text("{}\n")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "generated")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert _sh("index_push_pending", b).returncode != 0
