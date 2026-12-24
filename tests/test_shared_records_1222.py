# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Two Nadare processes that change one shared record keep each other's change.

Each of these files holds entries of several games and is replaced whole. Without a lock over the
read and the write, the second writer put back what it had read before the first one saved.
"""

from __future__ import annotations

import json
import threading

import pytest

from nadare.core import paths, runner_failures, sandboxpaths, secrets


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for key in ("DATA", "CONFIG", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{key}_HOME", str(tmp_path / key.lower()))
    monkeypatch.setattr(secrets, "_keyring_module", lambda: None)


def _between(monkeypatch, owner, name, other):
    """Run ``other`` in a second thread right after the first ``owner.name`` read.

    It may finish there (no lock) or wait for the first writer; the caller joins it.
    """
    real = getattr(owner, name)
    started: list[threading.Thread] = []

    def read(*args, **kwargs):
        value = real(*args, **kwargs)
        if not started:
            thread = threading.Thread(target=other, daemon=True)
            started.append(thread)
            thread.start()
            thread.join(0.5)
        return value

    monkeypatch.setattr(owner, name, read)
    return lambda: (started[0].join(10), started[0].is_alive())[1]


def test_two_saved_sign_ins_both_stay(monkeypatch):
    first, second = secrets.SecretStore(kind="a"), secrets.SecretStore(kind="b")
    stuck = _between(
        monkeypatch, secrets.SecretStore, "_load_file", lambda: second.set("two", "t2")
    )
    first.set("one", "t1")
    assert not stuck()
    assert first.get("one") == "t1"
    assert second.get("two") == "t2"


def test_signing_out_of_one_game_keeps_a_sign_in_saved_meanwhile(monkeypatch):
    first, second = secrets.SecretStore(kind="a"), secrets.SecretStore(kind="b")
    first.set("one", "t1")
    stuck = _between(
        monkeypatch, secrets.SecretStore, "_load_file", lambda: second.set("two", "t2")
    )
    first.delete("one")
    assert not stuck()
    assert first.get("one") is None
    assert second.get("two") == "t2"


def test_a_requested_runner_download_survives_another_games_exit(monkeypatch):
    stuck = _between(
        monkeypatch, runner_failures, "_load", lambda: runner_failures.request_reinstall("r1")
    )
    runner_failures.record_result("game", "r2", "failure")
    assert not stuck()
    assert runner_failures.reinstall_requested("r1")


def test_two_games_failing_together_are_both_counted(monkeypatch):
    notices = []
    stuck = _between(
        monkeypatch,
        runner_failures,
        "_load",
        lambda: notices.append(runner_failures.record_result("two", "r", "failure")),
    )
    notices.append(runner_failures.record_result("one", "r", "failure"))
    assert not stuck()
    assert sorted(notices) == [False, True]


def test_two_sandbox_links_are_both_remembered(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"XDG_STATE_HOME": str(tmp_path / "state"), "XDG_DATA_HOME": str(tmp_path / "data")}
    target = tmp_path / "target"

    def record(name):
        sandboxpaths._record_made_link(home / name, target, home=home, env=env)

    stuck = _between(monkeypatch, sandboxpaths, "_read_made_links", lambda: record("b"))
    record("a")
    assert not stuck()
    assert set(sandboxpaths._read_made_links(home, env)) == {str(home / "a"), str(home / "b")}


def test_an_unwritable_folder_still_reports_the_failed_save(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    store = secrets.SecretStore(blocked / "tokens.json")
    with pytest.raises((OSError, secrets.SecretStoreError)):
        store.set("one", "t1")


def test_the_lock_file_holds_no_sign_in():
    store = secrets.SecretStore(kind="a")
    store.set("one", "t1")
    folder = paths.config_dir()
    holders = [p.name for p in folder.iterdir() if p.is_file() and "t1" in p.read_text()]
    assert holders == [secrets.FALLBACK_NAME]
    assert json.loads((folder / secrets.FALLBACK_NAME).read_text()) == {"a:one": "t1"}
