# SPDX-License-Identifier: GPL-3.0-or-later
"""Leftovers of the fetch retry review (#1853), each with in-memory HTTP bodies only."""

from __future__ import annotations

import hashlib
import math

import pytest
from test_download import FakeResponse

from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled
from nadare.core.rangefile import RangePart, RangeReader

BROKEN = [math.nan, math.inf, -math.inf, -5.0, "soon", object()]
#: Stable test ids: ``repr(object())`` holds an address, which differs between xdist workers.
BROKEN_IDS = ["nan", "inf", "-inf", "negative", "text", "object"]


def _status_error(raw: object) -> dl.HTTPStatusError:
    exc = dl.HTTPStatusError("synthetic error", status=503)
    exc.retry_after = raw  # set past the constructor, as a wrapper or a subclass may do
    return exc


@pytest.mark.parametrize("raw", BROKEN, ids=BROKEN_IDS)
def test_a_broken_raw_retry_after_falls_back_to_the_backoff(raw):
    assert dl.usable_retry_after(_status_error(raw)) is None


@pytest.mark.parametrize(
    ("raw", "want"), [(0, 0.0), (7, 7.0), ("3", 3.0), (10**9, dl.RETRY_AFTER_MAX)]
)
def test_a_good_raw_retry_after_is_kept_and_capped(raw, want):
    assert dl.usable_retry_after(_status_error(raw)) == want


def test_an_error_without_retry_after_has_none():
    assert dl.usable_retry_after(OSError("reset")) is None


@pytest.mark.parametrize("raw", BROKEN, ids=BROKEN_IDS)
def test_download_waits_a_real_backoff_on_a_broken_retry_after(tmp_path, monkeypatch, raw):
    waits: list[float] = []
    calls: list[int] = []
    body = b"game"

    def open_response(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise _status_error(raw)
        return FakeResponse(body, headers={"Content-Length": str(len(body))})

    monkeypatch.setattr(dl, "http_open", open_response)
    monkeypatch.setattr(dl, "_sleep", lambda seconds, cancel: waits.append(seconds))
    dl.download("https://example.invalid/file", tmp_path / "g.bin", retries=3, backoff=2)
    assert len(waits) == 1
    assert math.isfinite(waits[0]) and waits[0] >= 2


def test_download_honours_a_valid_raw_retry_after(tmp_path, monkeypatch):
    waits: list[float] = []
    calls: list[int] = []
    body = b"game"

    def open_response(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise _status_error(7)
        return FakeResponse(body, headers={"Content-Length": str(len(body))})

    monkeypatch.setattr(dl, "http_open", open_response)
    monkeypatch.setattr(dl, "_sleep", lambda seconds, cancel: waits.append(seconds))
    dl.download("https://example.invalid/file", tmp_path / "g.bin", retries=3, backoff=2)
    assert waits == [7.0]


@pytest.mark.parametrize("raw", BROKEN, ids=BROKEN_IDS)
def test_rangefile_waits_the_normal_backoff_on_a_broken_retry_after(monkeypatch, raw):
    reader = RangeReader([RangePart("https://example.invalid/a", 4)], block_size=4, backoff=2)
    waits: list[float] = []
    calls: list[int] = []

    def fetch(part_index, start, end):
        calls.append(1)
        if len(calls) == 1:
            raise _status_error(raw)
        return b"abcd"

    monkeypatch.setattr(reader, "_fetch_block", fetch)
    monkeypatch.setattr(dl, "wait", lambda seconds, cancel: waits.append(seconds))
    try:
        assert reader.read(4) == b"abcd"
    finally:
        reader.close()
    assert waits == [2.0]


def test_rangefile_honours_a_valid_raw_retry_after(monkeypatch):
    reader = RangeReader([RangePart("https://example.invalid/a", 4)], block_size=4, backoff=2)
    waits: list[float] = []
    calls: list[int] = []

    def fetch(part_index, start, end):
        calls.append(1)
        if len(calls) == 1:
            raise _status_error(7)
        return b"abcd"

    monkeypatch.setattr(reader, "_fetch_block", fetch)
    monkeypatch.setattr(dl, "wait", lambda seconds, cancel: waits.append(seconds))
    try:
        assert reader.read(4) == b"abcd"
    finally:
        reader.close()
    assert waits == [7.0]


def _payload() -> bytes:
    return b"resumed bytes" * 64


def test_a_resumed_part_is_hashed_before_it_replaces_the_file(tmp_path, monkeypatch):
    payload = _payload()
    dest = tmp_path / "asset.bin"
    part = tmp_path / "asset.bin.part"
    part.write_bytes(payload)
    hashed: list[object] = []
    real_hash = dl.hash_file

    def hashing(path, *args, **kwargs):
        hashed.append(path)
        return real_hash(path, *args, **kwargs)

    monkeypatch.setattr(dl, "hash_file", hashing)
    monkeypatch.setattr(dl, "http_open", lambda *a, **k: pytest.fail("unexpected network"))
    result = dl.download(
        "https://example.invalid/asset",
        dest,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
    )
    assert result.resumed and dest.read_bytes() == payload
    # The staged file is hashed once and promoted; the destination is never hashed again.
    assert hashed == [part]


def test_a_resumed_part_that_fails_the_digest_is_not_promoted(tmp_path, monkeypatch):
    payload = _payload()
    dest = tmp_path / "asset.bin"
    part = tmp_path / "asset.bin.part"
    dest.write_bytes(b"previous file")
    part.write_bytes(payload)

    def boom(*a, **k):
        raise dl.DownloadError("offline")

    monkeypatch.setattr(dl, "http_open", boom)
    with pytest.raises(dl.DownloadError):
        dl.download(
            "https://example.invalid/asset",
            dest,
            expected_sha256=hashlib.sha256(b"other").hexdigest(),
            retries=1,
        )
    assert dest.read_bytes() == b"previous file"
    assert part.read_bytes() == payload


def test_a_stop_during_the_resumed_digest_keeps_the_old_file(tmp_path, monkeypatch):
    payload = _payload()
    dest = tmp_path / "asset.bin"
    part = tmp_path / "asset.bin.part"
    dest.write_bytes(b"previous file")
    part.write_bytes(payload)
    token = Cancel()
    real_hash = dl.hash_file

    def hashing(path, *args, **kwargs):
        token.cancel()
        return real_hash(path, *args, **kwargs)

    monkeypatch.setattr(dl, "hash_file", hashing)
    monkeypatch.setattr(dl, "http_open", lambda *a, **k: pytest.fail("unexpected network"))
    with pytest.raises(Cancelled):
        dl.download(
            "https://example.invalid/asset",
            dest,
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            cancel=token,
        )
    assert dest.read_bytes() == b"previous file"
    assert part.read_bytes() == payload
