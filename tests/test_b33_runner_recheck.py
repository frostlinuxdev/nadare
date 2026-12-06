# SPDX-License-Identifier: GPL-3.0-or-later
"""A requested or pending runner repair is not lost (#2260).

Three gaps between the crash-box re-download (#2161) and the one-time file check (#2162):
the default-runner check skipped a requested re-download once the file check had run; a file
check that found damage was recorded as done before the new copy arrived, so a failed
download hid the damage for good; and Chaos Zero Nightmare never ran the file check.
"""

from __future__ import annotations

import pytest

from nadare.core import runner_failures

TAG = "dwproton-11.0-17"


@pytest.fixture
def pinned(tmp_path, monkeypatch):
    from runner_layout import make_runner

    from nadare.core import runners

    folder = tmp_path / "runners"
    folder.mkdir()
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: folder)
    monkeypatch.setattr(runners, "steam_runners", lambda: [])
    tree = make_runner(folder / f"{TAG}-x86_64", version=f"1794581887 {TAG}")
    calls: list[dict] = []

    def install(runner_id, **kw):
        calls.append({"runner": runner_id, **kw})
        return tree

    monkeypatch.setattr(runners, "install", install)
    return tree, calls


def _checked_once():
    """A startup crash asked for the file check, and it ran and passed."""
    runner_failures.record_result("g", TAG, "failure", wine_crash=True)
    runner_failures.mark_verified(TAG)


def test_a_requested_download_runs_after_the_file_check_already_ran(pinned, tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends.direct import GenshinBackend
    from nadare.core import runners

    tree, calls = pinned
    _checked_once()
    runner_failures.request_reinstall(TAG)
    assert runners.needs_reinstall(tree) and not runners.needs_full_check(tree)
    backend = GenshinBackend(make_context(tmp_path, "direct-genshin", {"title": "t"}))
    monkeypatch.setattr(backend, "_wanted_family", lambda: "dwproton")
    monkeypatch.setattr(runners, "installed_pinned", lambda family: tree)
    backend._ensure_default_runner(strict=True)
    assert [c.get("force") for c in calls] == [True]


def test_a_damaged_runner_stays_due_for_a_check_when_its_download_fails(pinned, monkeypatch):
    from nadare.core import runners

    tree, _calls = pinned
    runner_failures.record_result("g", TAG, "failure", wine_crash=True)
    assert runners.needs_full_check(tree)
    monkeypatch.setattr(runners, "verify_runner", lambda *a, **kw: ["files/bin/wine"])

    def offline(*a, **kw):
        raise runners.RunnerError("offline")

    monkeypatch.setattr(runners, "install", offline)
    with pytest.raises(runners.RunnerError):
        runners.ensure_pinned("dwproton")
    assert runners.needs_full_check(tree)


def test_an_intact_runner_is_checked_only_once(pinned, monkeypatch):
    from nadare.core import runners

    tree, calls = pinned
    runner_failures.record_result("g", TAG, "failure", wine_crash=True)
    monkeypatch.setattr(runners, "verify_runner", lambda *a, **kw: [])
    assert runners.ensure_pinned("dwproton") == tree
    assert not runners.needs_full_check(tree) and calls == []


def test_czn_checks_its_runner_files_once_after_a_crash(pinned, tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends.czn.backend import CznBackend
    from nadare.core import runners

    tree, calls = pinned
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    runner_failures.record_result("g", TAG, "failure", wine_crash=True)
    checked: list[str] = []

    def verify(path, **kw):
        checked.append(path.name)
        return ["files/bin/wine"]

    monkeypatch.setattr(runners, "verify_runner", verify)
    assert backend._pinned_runner("dwproton") == tree
    assert checked == [tree.name]
    assert [c.get("force") for c in calls] == [True]


def test_czn_keeps_an_intact_runner_after_the_check(pinned, tmp_path, monkeypatch):
    from _backend_helpers import make_context

    from nadare.backends.czn.backend import CznBackend
    from nadare.core import runners

    tree, calls = pinned
    backend = CznBackend(make_context(tmp_path, CznBackend.kind))
    runner_failures.record_result("g", TAG, "failure", wine_crash=True)
    monkeypatch.setattr(runners, "verify_runner", lambda *a, **kw: [])
    assert backend._pinned_runner("dwproton") == tree
    assert calls == [] and not runners.needs_full_check(tree)
