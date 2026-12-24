# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Endfield's first Play fetches the publisher's launcher: Stop works and progress shows."""

from __future__ import annotations

import pytest

from nadare.backends import direct
from nadare.core import archivepins, installerpins
from nadare.core import download as dl
from nadare.core import endfield_shim as es
from nadare.core.events import Cancelled, Event
from tests._backend_helpers import make_context

URL = "https://launcher.hg-cdn.com/x/GryphlineLauncher.exe"


@pytest.fixture
def endfield(tmp_path, monkeypatch):
    prefix = tmp_path / "pfx"
    backend = direct.EndfieldBackend(
        make_context(tmp_path, "direct-endfield", {"prefix": str(prefix)})
    )
    game = prefix / "drive_c" / "Games" / "ArknightsEndfield" / "Endfield.exe"
    game.parent.mkdir(parents=True)
    game.write_bytes(b"MZ")
    monkeypatch.setattr(es, "build_shim", lambda out, **_kw: out)
    monkeypatch.setattr(
        installerpins, "pin_for", lambda _tag, url: archivepins.pin_from_bytes(url, b"nsis", 4096)
    )
    return backend, game


def test_stop_during_the_launcher_download_is_a_stop(endfield, monkeypatch):
    backend, game = endfield
    monkeypatch.setattr(dl, "fetch_json", lambda *_a, **_kw: {"exe_url": URL})

    def download(_url, _dest, *, cancel=None, **_kw):
        backend.ctx.cancel.cancel()  # Stop, pressed while the download runs
        assert cancel is not None, "the download does not know about Stop"
        cancel.raise_if_cancelled()

    monkeypatch.setattr(dl, "download", download)
    with pytest.raises(Cancelled):
        backend._direct_argv(game)
    left = [path.name for path in (backend._data_dir() / "shim").iterdir()]
    assert left == []


def test_stop_while_asking_for_the_launcher_is_a_stop(endfield, monkeypatch):
    backend, game = endfield

    def fetch_json(_url, *, cancel=None, **_kw):
        backend.ctx.cancel.cancel()
        assert cancel is not None, "the request does not know about Stop"
        cancel.raise_if_cancelled()

    monkeypatch.setattr(dl, "fetch_json", fetch_json)
    with pytest.raises(Cancelled):
        backend._direct_argv(game)


def test_the_launcher_download_shows_progress(endfield, monkeypatch):
    backend, game = endfield
    seen: list[Event] = []
    backend.ctx.emit = seen.append
    monkeypatch.setattr(dl, "fetch_json", lambda *_a, **_kw: {"exe_url": URL})
    progress = Event("step", "half way")

    def download(_url, _dest, *, emit=None, **_kw):
        if emit is not None:
            emit(progress)
        raise dl.DownloadError("offline")

    monkeypatch.setattr(dl, "download", download)
    with pytest.raises(Exception, match="offline"):
        backend._direct_argv(game)
    assert progress in seen
