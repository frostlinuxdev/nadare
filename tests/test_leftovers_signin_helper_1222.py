# SPDX-License-Identifier: GPL-3.0-or-later
"""A sign-in helper install that was killed does not keep its download forever."""

from __future__ import annotations

import os
import time

import pytest

from nadare.core import leftovers, paths, signin_helper


@pytest.fixture
def base(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(paths, "runners_dir", lambda: tmp_path / "runners")
    folder = signin_helper.root()
    folder.mkdir(parents=True)
    return folder


def _make(path, age):
    path.mkdir()
    (path / "helper.tar.gz.part").write_bytes(b"x" * 100)
    when = time.time() - age
    os.utime(path, (when, when))
    return path


def test_an_old_install_folder_goes_and_everything_else_stays(base, tmp_path):
    old = _make(base / ".install-abcd1234", 2 * leftovers.MIN_AGE)
    fresh = _make(base / ".install-efgh5678", 60)
    helper = _make(base / "1.2", 2 * leftovers.MIN_AGE)
    other = _make(base / ".install-mine", 2 * leftovers.MIN_AGE)
    target = _make(tmp_path / "target", 2 * leftovers.MIN_AGE)
    link = base / ".install-link5678"
    link.symlink_to(target)
    result = leftovers.sweep(temp_dir=tmp_path / "none")
    assert result.removed == [old]
    assert not old.exists()
    for kept in (fresh, helper, other, target, link):
        assert kept.exists()


def test_an_install_that_is_still_running_keeps_its_folder(base, tmp_path, monkeypatch):
    seen = []

    def slow_download(url, archive, **kwargs):
        work = archive.parent
        when = time.time() - 2 * leftovers.MIN_AGE
        os.utime(work, (when, when))
        seen.append((leftovers.sweep(temp_dir=tmp_path / "none").removed, work.is_dir()))
        raise signin_helper.download.DownloadError("stop here")

    monkeypatch.setattr(signin_helper.download, "download", slow_download)
    monkeypatch.setattr(signin_helper.selfupdate, "download_host_allowed", lambda url: True)
    with pytest.raises(signin_helper.HelperError):
        signin_helper.install()
    assert seen == [([], True)]
    assert list(base.iterdir()) == []
