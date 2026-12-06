# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2237: marker files in game-writable folders replace a planted link, never follow it.

The same rule as the install marker (#964): a symlink left at a marker's path (even a dangling
one, which ``exists()`` calls missing) must not make Nadare write into the file it points at.
"""

from __future__ import annotations

import json
import stat

import pytest
from test_1252_auto_tidy import wuwa  # noqa: F401 - a fixture

from nadare.backends.czn.backend_parts.prereqs import PrereqsMixin
from nadare.core import directdl as dd


def _plant(link, victim):
    victim.write_text("keep")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(victim)


@pytest.mark.parametrize("dangling", [False, True])
def test_the_kuro_tidy_mark_replaces_a_planted_link(wuwa, tmp_path, dangling):  # noqa: F811
    backend, root, _calls = wuwa
    victim = tmp_path / "victim.txt"
    mark = root / dd.STATE_DIR / backend._TIDY_MARK.format(version="3.8.0")
    _plant(mark, victim)
    if dangling:
        victim.unlink()
    backend.check_update()
    assert not mark.is_symlink()
    assert mark.read_text(encoding="utf-8")
    assert backend._tidy_mark_is_current(mark)
    if dangling:
        assert not victim.exists()
    else:
        assert victim.read_text() == "keep"


def test_the_predownload_ready_record_replaces_a_planted_link(tmp_path):
    rf = dd.RemoteFile(path="a.bin", url="https://cdn.example/a.bin", size=1, md5="0" * 32)
    plan = dd.Plan("T", "2", files=(rf,))
    cache = tmp_path / "cache"
    victim = tmp_path / "victim.txt"
    _plant(cache / "ready.json", victim)
    dd.predownload(plan, tmp_path / "game", cache, files=[])
    assert victim.read_text() == "keep"
    assert not (cache / "ready.json").is_symlink()
    assert json.loads((cache / "ready.json").read_text()) == {"version": "2", "files": 0}


class _Czn(PrereqsMixin):
    def __init__(self, stub):
        self._stub_path = stub
        self.said = []

    def _stub(self):
        return self._stub_path

    def info(self, text):
        self.said.append(text)


def test_the_czn_retired_stub_notice_replaces_a_planted_dangling_link(tmp_path):
    czn = _Czn(tmp_path / "pfx" / "drive_c" / "stub.dll")
    marker = czn._retired_c_notice_marker()
    victim = tmp_path / "victim.txt"
    _plant(marker, victim)
    victim.unlink()  # dangling: exists() calls the marker missing, so the notice is written
    czn._note_retired_c_choice("the profile")
    assert len(czn.said) == 1
    assert not marker.is_symlink() and marker.is_file()
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert not victim.exists()
