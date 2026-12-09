# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 arch11: a failed osu! install is a clean BackendError, not a crash."""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import native
from nadare.core import backends, download
from nadare.core.backends import BackendError
from nadare.core.directdl import DirectError
from nadare.core.events import Cancelled
from nadare.core.sources import osu as osu_source


@pytest.fixture
def osu(tmp_path):
    ctx = make_context(tmp_path, "native-osu", {"install_dir": str(tmp_path / "game" / "install")})
    return backends.get("native-osu")(ctx)


def _release() -> osu_source.Release:
    return osu_source.Release(
        "2026.1201.0-lazer",
        "https://github.com/ppy/osu/releases/download/2026.1201.0-lazer/osu.AppImage",
        100,
        "0" * 64,
    )


@pytest.mark.parametrize(
    "error",
    [DirectError("osu!: the release answer is not a list"), OSError("no network")],
)
def test_a_failed_release_lookup_is_a_backend_error(osu, monkeypatch, error):
    def fail():
        raise error

    monkeypatch.setattr(osu_source, "resolve", fail)
    with pytest.raises(BackendError, match="osu! could not be installed") as info:
        osu.install()
    assert info.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [download.DownloadError("HTTP 403"), download.IntegrityError("sha256 mismatch")],
)
def test_a_failed_download_is_a_backend_error(osu, monkeypatch, error):
    def fail(*a, **k):
        raise error

    monkeypatch.setattr(osu_source, "resolve", _release)
    monkeypatch.setattr(native.download, "download", fail)
    with pytest.raises(BackendError, match="osu! could not be installed") as info:
        osu.install()
    assert info.value.__cause__ is error


def test_a_folder_that_cannot_be_made_is_a_backend_error(osu, monkeypatch, tmp_path):
    monkeypatch.setattr(osu_source, "resolve", _release)
    monkeypatch.setattr(native.diskspace, "check_space", lambda *a, **k: None)
    blocker = tmp_path / "game"
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    with pytest.raises(BackendError, match="osu! could not be installed") as info:
        osu.install()
    assert isinstance(info.value.__cause__, OSError)


def test_stop_during_the_download_stays_a_cancel(osu, monkeypatch):
    def stopped(*a, **k):
        raise Cancelled("download cancelled")

    monkeypatch.setattr(osu_source, "resolve", _release)
    monkeypatch.setattr(native.download, "download", stopped)
    with pytest.raises(Cancelled):
        osu.install()
