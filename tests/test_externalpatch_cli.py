# SPDX-License-Identifier: GPL-3.0-or-later
"""``nadare patch external-*``: third-party patch tools from the command line (CPDD)."""

from __future__ import annotations

from pathlib import Path

import pytest

from nadare import app
from nadare.core import externalops, externalpatch
from nadare.core.config import Config

TOOL = externalpatch.CPDD_EN
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


class FakeBackend:
    kind = TOOL.kind

    def __init__(self, root: Path) -> None:
        self.root = root
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def info(self, text: str) -> None:
        self.said.append(text)


@pytest.fixture
def cli(tmp_path, monkeypatch):
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    backend = FakeBackend(root)
    path = tmp_path / "config.json"
    config = Config.load(path)
    config.add_profile("azur", backend="wine", title="Azur")
    config.save()
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    calls = []

    def fake_run(be, tool_id, *, consent, **kw):
        calls.append((tool_id, consent))
        (root / REL).write_bytes(b"english")
        record = externalpatch.make_record(
            TOOL, root, tag="patcher-v1", exe_sha256="ab" * 32, changed=[REL], game_build=None
        )
        externalpatch.save_record(root, record)
        return record

    monkeypatch.setattr(externalops, "run", fake_run)
    run = lambda *argv: app.run_cli(["-c", str(path), "patch", *argv, "-p", "azur"])  # noqa: E731
    return run, backend, calls


def test_status_lists_the_tool(cli, capsys):
    run, _, _ = cli
    assert run("external-status") == 0
    out = capsys.readouterr().out
    assert "cpdd-en none" in out


def test_run_without_yes_shows_the_notice_and_does_nothing(cli, capsys):
    run, backend, calls = cli
    assert run("external-run") == 2
    captured = capsys.readouterr()
    assert "closed-source" in captured.err and "--yes" in captured.err
    assert calls == []
    assert (backend.root / REL).read_bytes() == b"japanese"


def test_run_with_yes_runs_and_reports(cli, capsys):
    run, backend, calls = cli
    assert run("external-run", "--yes") == 0
    assert calls == [("cpdd-en", True)]
    assert (backend.root / REL).read_bytes() == b"english"
    run("external-status")
    assert "cpdd-en applied" in capsys.readouterr().out


def test_run_with_yes_still_prints_the_notice(cli, capsys):
    """Review M2: a copied ``--yes`` command must not skip what the user consents to."""
    run, _, _ = cli
    assert run("external-run", "--yes") == 0
    assert "closed-source" in capsys.readouterr().err


def test_forget_refuses_while_applied_then_drops_the_record(cli, capsys):
    run, backend, _ = cli
    run("external-run", "--yes")
    assert run("external-forget") == 1
    assert "Restore Japanese" in capsys.readouterr().err
    (backend.root / REL).write_bytes(b"japanese")
    assert run("external-forget") == 0
    run("external-status")
    assert "cpdd-en none" in capsys.readouterr().out


def test_unknown_tool_id_fails(cli, capsys):
    run, _, _ = cli
    assert run("external-run", "--id", "nope", "--yes") == 1
    assert "nope" in capsys.readouterr().err


@pytest.mark.parametrize("outcome", ["off", "unchanged"])
def test_the_cli_adds_no_done_line_of_its_own(cli, capsys, monkeypatch, outcome):
    """externalops ends every run with its own "done" line (test_externalops); the CLI printed
    a second one, and called a headless run "closed" (b29 final review)."""
    run, backend, _ = cli
    assert run("external-run", "--yes") == 0
    prior = externalpatch.load_record(backend.root, TOOL.id)
    capsys.readouterr()
    monkeypatch.setattr(
        externalops, "run", lambda *a, **k: None if outcome == "off" else prior
    )
    assert run("external-run", "--yes") == 0
    out = capsys.readouterr()
    text = out.out + out.err
    for line in ("patch is off", "closed without changes", "changed 1 game files"):
        assert line not in text


def test_external_restore_runs_the_headless_undo(cli, capsys, monkeypatch):
    """#2054: torikushiii puts Japanese back without a window."""
    run, _, _ = cli
    calls = []
    monkeypatch.setattr(externalops, "restore", lambda be, tool_id, **k: calls.append(tool_id))
    assert run("external-restore", "--id", externalpatch.TORIKUSHIII_EN.id) == 0
    assert calls == [externalpatch.TORIKUSHIII_EN.id]
    assert "Japanese" in capsys.readouterr().out


def test_external_restore_reports_a_refusal(cli, capsys, monkeypatch):
    run, _, _ = cli

    def refuse(be, tool_id, **k):
        raise externalops.BackendError("undoes its changes in its own window")

    monkeypatch.setattr(externalops, "restore", refuse)
    assert run("external-restore") == 1
    assert "own window" in capsys.readouterr().err


def test_external_restore_exits_8_while_the_game_runs(cli, capsys, monkeypatch):
    """Exit 8 means the game is running, as for external-run (b29 final review 2)."""
    run, _, _ = cli

    def refuse(be, tool_id, **k):
        raise externalops.BackendError("Stop the game before running torikushiii", 8)

    monkeypatch.setattr(externalops, "restore", refuse)
    assert run("external-restore") == 8
    assert "Stop the game" in capsys.readouterr().err


def test_external_restore_takes_the_remove_lock():
    from nadare import external_cli

    assert external_cli.LOCK_OPERATIONS["external-restore"] == "remove_patch"
