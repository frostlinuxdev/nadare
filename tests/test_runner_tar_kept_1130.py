# SPDX-License-Identifier: GPL-3.0-or-later
"""Stopping a runner while it unpacks keeps the verified tarball (audit 11-30 P05 F3).

``install`` deleted the tarball in a ``finally``, so Stop during the unpack threw away a
download of several hundred MB that ``_reuse_verified`` would have taken on the retry.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.core import runners
from nadare.core.events import Cancelled

TAG = "dwproton-11.0-17"


def _setup(tmp_path, monkeypatch, extract):
    tar = tmp_path / "runner.tar.gz"
    tar.write_bytes(b"fixture")
    monkeypatch.setattr(runners.paths, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(runners.paths, "runners_dir", lambda: tmp_path / "installed")
    monkeypatch.setattr(runners, "installed_pinned", lambda _: None)
    monkeypatch.setattr(runners.diskspace, "check_space", lambda *a: None)
    monkeypatch.setattr(runners, "_pinned_release", lambda spec: {
        "tag": TAG, "tar": {"name": tar.name, "size": 7,
        "browser_download_url": "https://github.com/fixture/runner"}, "sum": None,
    })
    monkeypatch.setattr(runners, "_reuse_verified", lambda *a, **k: None)
    monkeypatch.setattr(runners.download, "download", lambda *a, **k: SimpleNamespace(path=tar))
    monkeypatch.setattr(runners, "_extract", extract)
    return tar


def test_stop_during_the_unpack_keeps_the_tarball(tmp_path, monkeypatch):
    def stopped(*_a, **_k):
        raise Cancelled()

    tar = _setup(tmp_path, monkeypatch, stopped)
    with pytest.raises(Cancelled):
        runners.install("dwproton", emit=lambda _e: None)
    assert tar.exists()


def test_a_finished_or_failed_unpack_still_removes_the_tarball(tmp_path, monkeypatch):
    tar = _setup(tmp_path, monkeypatch, lambda *a, **k: tmp_path / TAG)
    runners.install("dwproton", emit=lambda _e: None)
    assert not tar.exists()

    def broken(*_a, **_k):
        raise runners.RunnerError("not a tar archive")

    tar = _setup(tmp_path, monkeypatch, broken)
    with pytest.raises(runners.RunnerError):
        runners.install("dwproton", emit=lambda _e: None)
    assert not tar.exists()
