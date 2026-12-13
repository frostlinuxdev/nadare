# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2263 items 2 and 4: more byte ranges than connections; one Retry-After pause per host."""

from __future__ import annotations

import email.utils
import time

import pytest
from test_download_speed_b28 import cdn

from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled


@pytest.fixture(autouse=True)
def _no_host_pauses():
    dl.clear_host_pauses()
    yield
    dl.clear_host_pauses()


# --- item 2: more ranges than connections ---------------------------------------------------


def test_range_layout_has_twice_the_spans_of_connections_2263(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "RANGE_THRESHOLD", 100000)
    data = bytes(range(256)) * 8192
    with cdn({"/file": data}) as s:
        dl.download(s["url"] + "/file", tmp_path / "file", expected_size=len(data), range_workers=4)
    assert (tmp_path / "file").read_bytes() == data
    spans = {r for _, r in s["requests"] if r and r != "bytes=0-0"}
    assert len(spans) == 8
    # Still no more connections at once than allowed (the probe has finished by then).
    assert s["download_peak"] <= 4


def test_span_count_is_capped_2263():
    assert dl.range_spans(1) == 1
    assert dl.range_spans(4) == 8
    assert dl.range_spans(dl._MAX_RANGE_WORKERS) == dl._MAX_RANGE_SPANS


def test_saved_layout_with_more_spans_than_the_old_cap_resumes_2263(tmp_path):
    meta = tmp_path / "file.part.ranges.json"
    meta.write_text('{"identity": "id", "spans": 64, "joined": 3}')
    assert dl._read_range_state(meta, "id") == (64, 3)
    meta.write_text('{"identity": "id", "spans": 65, "joined": 3}')
    assert dl._read_range_state(meta, "id") is None


def test_clear_ranges_removes_spans_above_the_worker_cap_2263(tmp_path):
    part = tmp_path / "file.part"
    (tmp_path / "file.part.ranges.json").write_text("{}")
    high = tmp_path / f"file.part-{dl._MAX_RANGE_SPANS - 1}.done"
    high.write_bytes(b"x")
    dl._clear_ranges(part)
    assert not high.exists()


# --- item 4: Retry-After per host -----------------------------------------------------------


def test_retry_after_http_date_form_2263():
    future = email.utils.formatdate(time.time() + 30, usegmt=True)
    seconds = dl.parse_retry_after(future)
    assert seconds is not None and 25 <= seconds <= 31
    past = email.utils.formatdate(time.time() - 300, usegmt=True)
    assert dl.parse_retry_after(past) == 0.0
    far = email.utils.formatdate(time.time() + 3600, usegmt=True)
    assert dl.parse_retry_after(far) == dl.RETRY_AFTER_MAX
    assert dl.parse_retry_after("not a date") is None
    assert dl.parse_retry_after("12") == 12.0


@pytest.mark.parametrize("status", [429, 503])
def test_throttle_with_retry_after_pauses_the_whole_host_2263(status):
    dl.HTTPStatusError("x", status=status, retry_after=5, url="https://cdn.example/a?t=1")
    assert 4 < dl.host_pause_left("https://cdn.example/other/file") <= 5
    assert dl.host_pause_left("https://CDN.example:443/b") > 4
    assert dl.host_pause_left("https://other.example/a") == 0


@pytest.mark.parametrize(("status", "retry_after"), [(404, 5), (500, 5), (429, None), (503, None)])
def test_other_errors_do_not_pause_the_host_2263(status, retry_after):
    dl.HTTPStatusError("x", status=status, retry_after=retry_after, url="https://cdn.example/a")
    assert dl.host_pause_left("https://cdn.example/a") == 0


def test_a_later_shorter_pause_does_not_shorten_the_first_2263():
    dl.hold_host("https://cdn.example/a", 10)
    dl.hold_host("https://cdn.example/b", 1)
    assert dl.host_pause_left("https://cdn.example/c") > 9


def test_pause_for_host_waits_and_stops_on_cancel_2263(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(dl, "_sleep", lambda seconds, cancel: slept.append(seconds))
    dl.pause_for_host("https://cdn.example/a", None)
    assert slept == []
    dl.hold_host("https://cdn.example/a", 3)
    dl.pause_for_host("https://cdn.example/b", None)
    assert slept and 2 < slept[0] <= 3

    monkeypatch.undo()
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        dl.pause_for_host("https://cdn.example/b", cancel)


def test_pool_open_waits_for_a_paused_host_2263(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(dl, "_sleep", lambda seconds, cancel: slept.append(seconds))
    pool = dl.HttpClientPool(5)
    monkeypatch.setattr(pool, "_open", lambda url, **kw: "response")
    dl.hold_host("https://cdn.example/a", 4)
    assert pool.open("https://cdn.example/other") == "response"
    assert slept and slept[0] > 3


def test_http_open_waits_for_a_paused_host_2263(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(dl, "_sleep", lambda seconds, cancel: slept.append(seconds))

    class Opener:
        def open(self, request, timeout=None):
            raise OSError("offline")

    monkeypatch.setattr(dl, "_build_opener", lambda redirect_allowed: Opener())
    dl.hold_host("https://cdn.example/a", 4)
    with pytest.raises(dl.DownloadError):
        dl.http_open("https://cdn.example/b")
    assert slept and slept[0] > 3


def test_waiting_out_the_errors_own_retry_after_serves_the_host_pause_2263():
    exc = dl.HTTPStatusError("x", status=429, retry_after=5, url="https://cdn.example/a")
    assert dl.host_pause_left("https://cdn.example/a") > 4
    dl.served_host_pause(exc)
    assert dl.host_pause_left("https://cdn.example/a") == 0


def test_a_longer_pause_set_later_survives_the_first_being_served_2263():
    first = dl.HTTPStatusError("x", status=429, retry_after=2, url="https://cdn.example/a")
    dl.HTTPStatusError("x", status=503, retry_after=9, url="https://cdn.example/b")
    dl.served_host_pause(first)
    assert dl.host_pause_left("https://cdn.example/c") > 8


def test_retry_after_is_waited_once_per_retry_2263(tmp_path, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(dl, "_sleep", lambda delay, cancel: sleeps.append(delay))
    answers = iter([503, 200])

    class Resp:
        def __init__(self, status):
            self.status = status
            self.headers = {"Content-Length": "4"}

    def fake_open(url, *, headers, timeout, redirect_allowed, pool):
        status = next(answers)
        if status != 200:
            raise dl.HTTPStatusError("busy", status=status, retry_after=3, url=url)
        raise dl.DownloadError("stop here")

    monkeypatch.setattr(dl, "_open_stream", fake_open)
    with pytest.raises(dl.DownloadError):
        dl.download_range("https://cdn.example/f", 0, 3, open(tmp_path / "f", "wb"), retries=2)
    assert sleeps == [3]
