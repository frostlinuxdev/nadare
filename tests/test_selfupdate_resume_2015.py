# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P08 F4 (#2015): the AppImage download resumes after a dropped connection.

The self-update was the one large download that opted out of resuming: a dropped connection
restarted it from byte 0, and the flow deleted the partial file when the retries ran out, so the
next click began from zero again. On a link that drops every few dozen MB it never finished.
"""

from __future__ import annotations

import hashlib
import time

import pytest
from _httpserver import Server
from PyQt6.QtWidgets import QApplication
from test_selfupdate_flow import INFO, _collect, _steps, _wait

from nadare.core import download, selfupdate
from nadare.core.download import DownloadError, IntegrityError
from nadare.gui.selfupdate_flow import SelfUpdateFlow

BODY = bytes(range(256)) * 400  # 100 KiB
SHA = hashlib.sha256(BODY).hexdigest()


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ---- core: download_verified resumes ---------------------------------------------------------
def test_a_partial_download_is_resumed_not_restarted(tmp_path):
    dest = tmp_path / ".Nadare.AppImage.download"
    dest.with_name(dest.name + ".part").write_bytes(BODY[:60_000])
    server = Server({"/n.AppImage": BODY})
    try:
        selfupdate.download_verified(
            server.url + "/n.AppImage", dest, SHA, allowed=lambda url: True
        )
    finally:
        server.close()
    assert dest.read_bytes() == BODY
    assert server.ranges and server.ranges[0][1] == 60_000
    assert server.bytes_served <= len(BODY) - 60_000


def test_a_wrong_partial_is_dropped_and_fetched_again(tmp_path):
    dest = tmp_path / ".Nadare.AppImage.download"
    dest.with_name(dest.name + ".part").write_bytes(b"x" * 60_000)  # an older release's bytes
    server = Server({"/n.AppImage": BODY})
    try:
        selfupdate.download_verified(
            server.url + "/n.AppImage", dest, SHA, allowed=lambda url: True
        )
    finally:
        server.close()
    assert dest.read_bytes() == BODY


# ---- the GUI flow keeps what a network failure leaves ----------------------------------------
def _run(qapp, tmp_path, error):
    def drop(url, dest, sha256, **kwargs):
        dest.with_name(dest.name + ".part").write_bytes(b"half")
        raise error

    steps = _steps(tmp_path, download_verified=drop)
    flow = SelfUpdateFlow(steps=steps)
    seen = _collect(flow)
    assert flow.start(INFO)
    assert _wait(qapp, lambda: bool(seen["failed"]))
    assert _wait(qapp, lambda: not flow.running)
    return steps


def test_a_network_failure_keeps_the_part_for_the_next_try(qapp, tmp_path):
    _run(qapp, tmp_path, DownloadError("connection reset"))
    assert [p.read_bytes() for p in tmp_path.glob(".*.download.part")] == [b"half"]


def test_a_checksum_failure_still_removes_the_part(qapp, tmp_path):
    _run(qapp, tmp_path, IntegrityError("sha256 mismatch"))
    assert not list(tmp_path.glob(".*.download*"))


def test_other_releases_leftovers_are_removed_when_an_update_starts(qapp, tmp_path):
    old = tmp_path / ".Nadare-0.1.0b18-x86_64.AppImage.download.part"
    old.write_bytes(b"old release")
    unrelated = tmp_path / ".something-else.part"
    unrelated.write_bytes(b"keep")
    steps = _steps(tmp_path)
    flow = SelfUpdateFlow(steps=steps)
    seen = _collect(flow)
    assert flow.start(INFO)
    assert _wait(qapp, lambda: bool(seen["installed"]))
    assert _wait(qapp, lambda: not flow.running)
    assert not old.exists()
    assert unrelated.read_bytes() == b"keep"


def test_a_link_with_a_leftover_name_is_not_followed(qapp, tmp_path):
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    link = tmp_path / ".Nadare-0.1.0b18-x86_64.AppImage.download.part"
    link.symlink_to(victim)
    steps = _steps(tmp_path)
    flow = SelfUpdateFlow(steps=steps)
    seen = _collect(flow)
    assert flow.start(INFO)
    assert _wait(qapp, lambda: bool(seen["installed"]))
    time.sleep(0.05)
    assert victim.read_bytes() == b"keep"


def test_the_download_call_asks_for_resume(monkeypatch, tmp_path):
    seen = {}

    def fake(url, dest, **kwargs):
        seen.update(kwargs)
        dest.write_bytes(b"x")

    monkeypatch.setattr(download, "download", fake)
    selfupdate.download_verified("https://x/n", tmp_path / "n", SHA, allowed=lambda url: True)
    assert seen["resume"] is True
