# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #1969: ToF/NTE Pak member range threshold, refetch, 416 fallback, resume & space."""

from __future__ import annotations

import dataclasses
import hashlib
import http.server
import json
import logging
import socketserver
import threading

import pytest
from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core.events import Cancel, Cancelled
from nadare.core.sources import nte

RES_ROOT = "https://ntecdn1.perfectworld.com/clientRes/PC_140"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _obj_route(data: bytes) -> str:
    digest = _md5(data)
    return f"/Res/{digest[0]}/{digest}.{len(data)}"


def _build_pak(
    entries: list[tuple[str, bytes, int]],
    *,
    leading_pad: int = 256,
    trailing_pad: int = 0,
) -> tuple[bytes, str, dict[str, tuple[int, int]]]:
    buf = bytearray(b"P" * leading_pad)
    rows: list[str] = []
    spans: dict[str, tuple[int, int]] = {}
    for name, payload, gap_before in entries:
        start = len(buf)
        buf.extend(b"H" * gap_before)
        offset = len(buf)
        buf.extend(payload)
        spans[name] = (offset, len(payload))
        rows.append(
            f'<Entry name="{name}" start="{start}" offset="{offset}" '
            f'size="{len(payload)}" md5="{_md5(payload)}"/>'
        )
    if trailing_pad:
        buf.extend(b"T" * trailing_pad)
    blob = bytes(buf)
    xml = f'<Pak md5="{_md5(blob)}" filesize="{len(blob)}">{"".join(rows)}</Pak>'
    return blob, xml, spans


def _reslist_xml(pak_xmls: list[str], *, version: str = "1.5.0") -> str:
    return (
        f'<?xml version="1.0" ?>\n<ResList version="{version}" tag="baseTag">'
        f"<Package>{''.join(pak_xmls)}</Package></ResList>"
    )


def _point_to_server(plan: dd.Plan, server_url: str) -> dd.Plan:
    def rewrite(rf: dd.RemoteFile) -> dd.RemoteFile:
        return dataclasses.replace(rf, url=server_url + rf.url.removeprefix(RES_ROOT))

    return dataclasses.replace(
        plan,
        files=tuple(rewrite(rf) for rf in plan.files),
        archives=tuple(dataclasses.replace(a, source=rewrite(a.source)) for a in plan.archives),
    )


@pytest.fixture
def server():
    made: list[Server] = []

    def make(objects: dict[str, bytes]) -> Server:
        s = Server(objects)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def _custom_server(handler_cls: type[http.server.BaseHTTPRequestHandler]):
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_range_path_requests_only_member_bytes_plus_merged_gaps(server, tmp_path):
    """Sparse Pak fetches exact member bytes plus small coalesced header gaps only."""
    m1 = b"ONE_" * 512  # 2048 B
    m2 = b"TWO_" * 512  # 2048 B
    m3 = b"THR_" * 1024  # 4096 B
    small_gap = 200
    blob, pak_xml, _ = _build_pak(
        [("a/m1.bin", m1, 100), ("a/m2.bin", m2, small_gap), ("a/m3.bin", m3, 40_000)],
        leading_pad=10_000,
        trailing_pad=50_000,
    )
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    res = dd.sync(plan, dest, workers=1)

    assert (dest / "a/m1.bin").read_bytes() == m1
    assert (dest / "a/m2.bin").read_bytes() == m2
    assert (dest / "a/m3.bin").read_bytes() == m3
    expected_bytes = len(m1) + small_gap + len(m2) + len(m3)
    assert len(s.ranges) == 2
    assert s.bytes_served == expected_bytes
    assert res.fetched_bytes == expected_bytes


def test_range_ignored_200_falls_back_once_with_one_log_line(server, tmp_path, caplog):
    """Server returning 200 to Range falls back once per object with one log line."""
    a_data = b"ALPHA" * 400
    b_data = b"BETA_" * 400
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 50_000)])
    s = server({_obj_route(blob): blob})
    s.ignore_range = True
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    with caplog.at_level(logging.INFO, logger="nadare.core.directdl"):
        dd.sync(plan, dest, workers=2)

    assert (dest / "a.bin").read_bytes() == a_data
    assert (dest / "b.bin").read_bytes() == b_data
    fallback_logs = [r for r in caplog.records if "fell back to full archive" in r.getMessage()]
    assert len(fallback_logs) == 1
    assert s.ranges == []


def test_range_416_falls_back_once_with_one_log_line(tmp_path, caplog):
    """Server returning 416 to Range falls back once to whole-object GET with one log line."""
    a_data = b"416_A" * 400
    b_data = b"416_B" * 400
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 50_000)])
    route = _obj_route(blob)
    range_416 = 0
    full_200 = 0

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal range_416, full_200
            if self.path != route:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.headers.get("Range"):
                range_416 += 1
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(blob)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            full_200 += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

    srv, url = _custom_server(Handler)
    try:
        plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), url)
        dest = tmp_path / "game"
        with caplog.at_level(logging.INFO, logger="nadare.core.directdl"):
            dd.sync(plan, dest, workers=1)

        assert range_416 == 1
        assert full_200 == 1
        assert (dest / "a.bin").read_bytes() == a_data
        assert (dest / "b.bin").read_bytes() == b_data
        fallback_logs = [r for r in caplog.records if "fell back to full archive" in r.getMessage()]
        assert len(fallback_logs) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_bad_slice_hash_refetches_that_slice_once_and_recovers(tmp_path):
    """A single bad slice hash refetches only that slice once without whole-object fallback."""
    a_data = b"GOOD_A" * 400
    b_data = b"GOOD_B" * 400
    blob, pak_xml, spans = _build_pak(
        [("a.bin", a_data, 100), ("b.bin", b_data, 200)],
        trailing_pad=50_000,
    )
    route = _obj_route(blob)
    b_start, b_size = spans["b.bin"]
    b_end = b_start + b_size - 1
    seen_ranges: list[tuple[int, int]] = []
    full_gets = 0
    corrupted_once = False

    class GlitchOnceHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal full_gets, corrupted_once
            if self.path != route:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                first, _, last = rng[6:].partition("-")
                start, end = int(first), int(last)
                seen_ranges.append((start, end))
                chunk = bytearray(blob[start : end + 1])
                if not corrupted_once and start <= b_start <= end:
                    corrupted_once = True
                    rel = b_start - start
                    chunk[rel] ^= 0xFF
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(blob)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(bytes(chunk))
                return
            full_gets += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

    srv, url = _custom_server(GlitchOnceHandler)
    try:
        plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), url)
        dest = tmp_path / "game"
        dd.sync(plan, dest, workers=1)

        assert full_gets == 0
        assert len(seen_ranges) == 2
        # First request was the coalesced span [a.bin..b.bin]; second refetched b.bin only.
        assert seen_ranges[1] == (b_start, b_end)
        assert (dest / "a.bin").read_bytes() == a_data
        assert (dest / "b.bin").read_bytes() == b_data
    finally:
        srv.shutdown()
        srv.server_close()


def test_bad_slice_hash_refetches_once_then_raises_clear_error(server, tmp_path):
    """Persistent bad slice hash refetches that slice once, then fails with a clear error."""
    a_data = b"VALID_A" * 400
    b_data = b"ACTUAL_B" * 400
    blob, pak_xml, spans = _build_pak(
        [("a.bin", a_data, 100), ("b.bin", b_data, 20_000)],
        trailing_pad=30_000,
    )
    bad_xml = pak_xml.replace(_md5(b_data), "0" * 32)
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([bad_xml]), RES_ROOT, "1"), s.url)

    b_start, b_size = spans["b.bin"]
    b_range = (_obj_route(blob), b_start, b_start + b_size - 1)

    dest = tmp_path / "game"
    with pytest.raises(dd.DirectError, match=r"md5 mismatch.*b\.bin"):
        dd.sync(plan, dest, workers=1)

    # b.bin was fetched initially and refetched exactly once via Range before giving up.
    assert s.ranges.count(b_range) == 2
    assert not (dest / "a.bin").exists()
    assert not (dest / "b.bin").exists()


def test_stop_mid_object_then_resume_leaves_no_half_written_member(server, tmp_path):
    """Stop mid-object leaves no half-written member at final path; resuming completes cleanly."""
    a_data = b"STOP_A" * 500
    b_data = b"STOP_B" * 500
    blob, pak_xml, _ = _build_pak(
        [("a.bin", a_data, 100), ("b.bin", b_data, 30_000)],
        trailing_pad=30_000,
    )
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    class _CancelAfterFirstSpan(Cancel):
        @property
        def cancelled(self) -> bool:
            if len(s.ranges) >= 1:
                self.cancel()
            return super().cancelled

    dest = tmp_path / "game"
    with pytest.raises(Cancelled):
        dd.sync(plan, dest, cancel=_CancelAfterFirstSpan(), workers=1)

    assert not (dest / "a.bin").exists()
    assert not (dest / "b.bin").exists()
    assert not list(dest.rglob("*.part"))

    # Resume completes via Range and installs both members intact.
    ranges_before = len(s.ranges)
    res = dd.sync(plan, dest, workers=1)
    assert res == {"downloaded": 1, "skipped": 0}
    assert len(s.ranges) - ranges_before == 2
    assert (dest / "a.bin").read_bytes() == a_data
    assert (dest / "b.bin").read_bytes() == b_data


def test_above_threshold_object_uses_whole_fetch_as_today(server, tmp_path):
    """When needed members cover >= 95% of the Pak, fetch whole object in one GET."""
    a_data = b"DENSE_A" * 5000  # 35,000 B
    b_data = b"DENSE_B" * 5000  # 35,000 B
    blob, pak_xml, _ = _build_pak(
        [("a.bin", a_data, 100), ("b.bin", b_data, 100)],
        leading_pad=256,
        trailing_pad=0,
    )
    # 70,000 / 70,456 = 99.35% >= 95%
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    dd.sync(plan, dest, workers=1)

    assert s.ranges == []
    assert len(s.requests) == 1
    assert s.bytes_served == len(blob)
    assert (dest / "a.bin").read_bytes() == a_data
    assert (dest / "b.bin").read_bytes() == b_data
    record = json.loads((dest / dd.STATE_DIR / f"{plan.archives[0].name}.done").read_text())
    assert record["md5"] == _md5(blob)
    assert "verified" not in record


def test_repair_single_damaged_member_in_dense_pak_uses_range_path(server, tmp_path):
    """A dense Pak installs whole, then repairing one damaged member uses Range."""
    entries = [(f"f{i}.bin", bytes([i + 1]) * 20_000, 100) for i in range(4)]
    blob, pak_xml, spans = _build_pak(entries, leading_pad=256, trailing_pad=0)
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    dd.sync(plan, dest, workers=1)
    assert s.ranges == []  # dense Pak took the whole-object path on fresh install

    # Damage one member (25% of Pak < 95% threshold).
    (dest / "f2.bin").write_bytes(b"X" * 20_000)
    f0_mtime = (dest / "f0.bin").stat().st_mtime_ns
    bytes_before = s.bytes_served

    dd.sync(plan, dest, workers=1)
    assert (dest / "f2.bin").read_bytes() == entries[2][1]
    assert (dest / "f0.bin").stat().st_mtime_ns == f0_mtime
    f2_off, f2_sz = spans["f2.bin"]
    assert s.ranges == [(_obj_route(blob), f2_off, f2_off + f2_sz - 1)]
    assert s.bytes_served - bytes_before == f2_sz


def test_disk_space_estimate_counts_only_slice_bytes_on_range_path(server, tmp_path, monkeypatch):
    """plan_size and check_space count only slice bytes on the range path, not the whole Pak."""
    m1 = b"S1" * 2500  # 5,000 B
    m2 = b"S2" * 2500  # 5,000 B
    sparse_blob, sparse_xml, _ = _build_pak(
        [("s1.bin", m1, 100), ("s2.bin", m2, 80_000)],
        leading_pad=10_000,
        trailing_pad=100_000,
    )
    dense_blob, dense_xml, _ = _build_pak(
        [("d1.bin", b"D1" * 20_000, 100), ("d2.bin", b"D2" * 20_000, 100)],
        leading_pad=256,
        trailing_pad=0,
    )
    s = server({_obj_route(sparse_blob): sparse_blob, _obj_route(dense_blob): dense_blob})
    sparse_plan = _point_to_server(
        nte.plan_from_xml(_reslist_xml([sparse_xml]), RES_ROOT, "1"), s.url
    )
    dense_plan = _point_to_server(
        nte.plan_from_xml(_reslist_xml([dense_xml]), RES_ROOT, "1"), s.url
    )

    sparse_size = dd.plan_size(sparse_plan)
    assert sparse_size.download == len(m1) + len(m2)
    assert sparse_size.install == len(m1) + len(m2)
    assert sparse_size.download < len(sparse_blob) // 10

    dense_size = dd.plan_size(dense_plan)
    assert dense_size.download == len(dense_blob)
    assert dense_size.install == 80_000

    checked: list[int] = []
    real_check = dd.diskspace.check_space

    def spy_check(path, needed, *args, **kwargs):
        checked.append(needed)
        return real_check(path, needed, *args, **kwargs)

    monkeypatch.setattr(dd.diskspace, "check_space", spy_check)
    dd.sync(sparse_plan, tmp_path / "sparse", workers=1)
    assert checked == [len(m1) + len(m2)]
