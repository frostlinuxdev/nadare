# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A connection that breaks mid-download is a failed download, not a failed installer."""

from __future__ import annotations

import http.client

import pytest

from nadare.core import download, process, selfupdate, vcredist
from nadare.core.events import Cancel

MICROSOFT = "https://download.microsoft.com/vc_redist.x64.exe"


class Reply:
    """An answered request whose body is ``blocks``; an exception in it is raised."""

    def __init__(self, blocks, *, length="1000", url=MICROSOFT):
        self.blocks = list(blocks)
        self.headers = {"Content-Length": length}
        self.url = url
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self.url

    def read(self, _amount=-1):
        block = self.blocks.pop(0) if self.blocks else b""
        if isinstance(block, Exception):
            raise block
        return block


CUT = http.client.IncompleteRead(b"", 900)


@pytest.fixture
def ensure(tmp_path, monkeypatch):
    prefix = tmp_path / "pfx"
    (prefix / "drive_c" / "windows" / "system32").mkdir(parents=True)

    def run(reply):
        events: list = []
        monkeypatch.setattr(vcredist._net, "http_open", lambda *a, **k: reply())
        vcredist.ensure(
            prefix, profile={}, cache_dir=tmp_path / "cache", run_in_prefix=lambda argv: 0,
            emit=events.append, cancel=Cancel(), index_pins_fn=set, index_source_fn=str,
            display_fn=lambda: True,
        )
        return prefix, " ".join(event.message for event in events)

    return run


@pytest.mark.parametrize(
    "reply",
    [
        lambda: Reply([b"x" * 100, CUT]),
        lambda: Reply([b"x" * 100, http.client.HTTPException("bad chunk")]),
        lambda: Reply([b"x" * 100], length="a lot"),
        lambda: Reply([b"x" * 100], length="10"),
        lambda: Reply([b"x" * 100], url="https://portal.example/login"),
    ],
    ids=["cut", "bad-reply", "bad-length", "too-long", "sent-elsewhere"],
)
def test_a_broken_vcredist_download_is_tried_again_at_the_next_launch(ensure, tmp_path, reply):
    prefix, said = ensure(reply)
    assert "download failed" in said
    assert not (prefix / vcredist.FAILED_MARKER).exists()
    assert not list((tmp_path / "cache").glob(".*.part"))


def test_a_cut_connection_during_the_signature_check_is_an_ordinary_download_error(monkeypatch):
    monkeypatch.setattr(download, "http_open", lambda *a, **k: Reply([CUT]))
    with pytest.raises(download.DownloadError):
        selfupdate._fetch_sums("https://github.com/x/SHA256SUMS")


@pytest.mark.parametrize("exe, name", [("/usr/bin/game", "game")])
def test_a_process_without_a_name_does_not_stop_the_scan(monkeypatch, exe, name):
    monkeypatch.setattr(process, "_read_cmdline", lambda pid: ([], exe, ""))
    assert {found.name for found in process.iter_processes()} == {name}
