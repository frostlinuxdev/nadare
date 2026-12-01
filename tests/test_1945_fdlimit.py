# SPDX-License-Identifier: GPL-3.0-or-later
"""The open-file limit is raised for the games, and doctor reports /dev/ntsync (#1945).

With a 1024 soft RLIMIT_NOFILE, esync can run out of file descriptors and the game dies.
Nadare raises the soft limit to the hard limit at startup, so every game it starts inherits it.
"""

from __future__ import annotations

import resource

import pytest

from nadare.core import fdlimit


class FakeRlimit:
    def __init__(self, soft, hard, fail=False):
        self.limits = (soft, hard)
        self.fail = fail
        self.calls: list = []

    def get(self, which):
        assert which == resource.RLIMIT_NOFILE
        return self.limits

    def set(self, which, value):
        assert which == resource.RLIMIT_NOFILE
        self.calls.append(value)
        if self.fail:
            raise ValueError("not allowed")
        self.limits = value


@pytest.fixture
def fake(monkeypatch):
    def install(soft, hard, fail=False):
        rl = FakeRlimit(soft, hard, fail)
        monkeypatch.setattr(fdlimit.resource, "getrlimit", rl.get)
        monkeypatch.setattr(fdlimit.resource, "setrlimit", rl.set)
        return rl

    return install


def test_the_soft_limit_is_raised_to_the_hard_limit(fake):
    rl = fake(1024, 524288)
    assert fdlimit.raise_nofile() == (1024, 524288)
    assert rl.calls == [(524288, 524288)]


def test_an_unlimited_hard_limit_is_capped(fake):
    rl = fake(1024, resource.RLIM_INFINITY)
    fdlimit.raise_nofile()
    assert rl.calls == [(fdlimit.CAP, resource.RLIM_INFINITY)]


def test_a_soft_limit_already_high_is_left_alone(fake):
    rl = fake(524288, 524288)
    assert fdlimit.raise_nofile() == (524288, 524288)
    assert rl.calls == []


def test_a_refusal_never_raises(fake):
    rl = fake(1024, 4096, fail=True)
    assert fdlimit.raise_nofile() == (1024, 1024)
    assert rl.calls == [(4096, 4096)]


def _quiet_doctor(monkeypatch):
    from nadare.core import graphics, process, runners

    monkeypatch.setattr(graphics, "vulkan_info", lambda **k: graphics.VulkanInfo(False))
    monkeypatch.setattr(graphics, "dxvk_ok", lambda: False)
    monkeypatch.setattr(process, "which", lambda name, **k: None)
    monkeypatch.setattr(runners, "all_runners", list)


def test_the_cli_raises_the_limit_at_startup(monkeypatch):
    from nadare import app

    _quiet_doctor(monkeypatch)
    called: list = []
    monkeypatch.setattr(fdlimit, "raise_nofile", lambda: called.append(1) or (1, 1))
    app.run_cli(["doctor"])
    assert called


def test_the_gui_raises_the_limit_at_startup():
    from pathlib import Path

    src = Path(fdlimit.__file__).resolve().parents[1] / "gui" / "__init__.py"
    assert "fdlimit.raise_nofile()" in src.read_text()


# ---- doctor ------------------------------------------------------------------------------


def test_doctor_line_when_ntsync_is_usable(tmp_path, monkeypatch):
    dev = tmp_path / "ntsync"
    dev.write_bytes(b"")
    monkeypatch.setattr(fdlimit, "NTSYNC", str(dev))
    assert fdlimit.ntsync_line() == "ntsync: /dev/ntsync available"


def test_doctor_line_when_ntsync_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(fdlimit, "NTSYNC", str(tmp_path / "none"))
    line = fdlimit.ntsync_line()
    assert line.startswith("ntsync: not available")
    assert "esync" in line


def test_doctor_line_when_ntsync_is_not_accessible(tmp_path, monkeypatch):
    dev = tmp_path / "ntsync"
    dev.write_bytes(b"")
    monkeypatch.setattr(fdlimit, "NTSYNC", str(dev))
    monkeypatch.setattr(fdlimit.os, "access", lambda *_a: False)
    assert "permission" in fdlimit.ntsync_line()


def test_doctor_line_for_a_low_file_limit(fake):
    fake(1024, 1024)
    line = fdlimit.nofile_line()
    assert "1024" in line and "low" in line


def test_doctor_line_for_a_good_file_limit(fake):
    fake(524288, 524288)
    assert fdlimit.nofile_line() == "open file limit: 524288"


def test_doctor_prints_both_lines(monkeypatch, capsys):
    _quiet_doctor(monkeypatch)
    monkeypatch.setattr(fdlimit, "ntsync_line", lambda: "ntsync: TEST")
    monkeypatch.setattr(fdlimit, "nofile_line", lambda: "open file limit: TEST")
    from nadare.app import run_cli

    run_cli(["doctor"])
    out = capsys.readouterr().out
    assert "ntsync: TEST" in out
    assert "open file limit: TEST" in out


def test_troubleshooting_mentions_res_options():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "docs" / "TROUBLESHOOTING.md").read_text()
    assert "RES_OPTIONS" in text
