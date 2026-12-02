# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2120: Range-downloading only needed members of ToF/NTE <Pak> containers."""

from __future__ import annotations

import dataclasses
import hashlib
import http.server
import importlib.util
import io
import json
import socketserver
import threading
import urllib.parse
import zipfile
from pathlib import Path

import pytest
from _httpserver import Server

from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core import lastdiff
from nadare.core.events import Cancel, Cancelled, Event
from nadare.core.sources import nte, tof

FIX = Path(__file__).parent / "fixtures" / "catalog"
PATCHES = Path(__file__).parent / "data" / "hdiffpatch"
RES_ROOT = "https://ntecdn1.perfectworld.com/clientRes/PC_140"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_pak(
    entries: list[tuple[str, bytes, int]],
    *,
    leading_pad: int = 256,
    trailing_pad: int = 0,
) -> tuple[bytes, str, dict[str, tuple[int, int]]]:
    """Build a synthetic <Pak> blob and its <Pak> XML element.

    Each item in ``entries`` is ``(name, payload, gap_before)``.
    Returns ``(blob, pak_xml, spans)`` where ``spans[name] = (offset, size)``.
    """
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


def _reslist_xml(
    pak_xmls: list[str],
    *,
    files: list[tuple[str, bytes]] = (),
    version: str = "1.5.0",
) -> str:
    parts = [f'<?xml version="1.0" ?>\n<ResList version="{version}" tag="baseTag">']
    for name, data in files:
        parts.append(f'<Res filename="{name}" filesize="{len(data)}" md5="{_md5(data)}"/>')
    if pak_xmls:
        parts.append("<Package>" + "".join(pak_xmls) + "</Package>")
    parts.append("</ResList>")
    return "\n".join(parts)


def _point_to_server(plan: dd.Plan, server_url: str, root: str = RES_ROOT) -> dd.Plan:
    def rewrite(rf: dd.RemoteFile) -> dd.RemoteFile:
        return dataclasses.replace(rf, url=server_url + rf.url.removeprefix(root))

    extra = dict(plan.extra)
    if lastdiff.EXTRA_KEY in extra:
        extra[lastdiff.EXTRA_KEY] = tuple(
            dataclasses.replace(row, patch=rewrite(row.patch)) for row in extra[lastdiff.EXTRA_KEY]
        )
    return dataclasses.replace(
        plan,
        files=tuple(rewrite(rf) for rf in plan.files),
        archives=tuple(dataclasses.replace(a, source=rewrite(a.source)) for a in plan.archives),
        extra=extra,
    )


def _obj_route(data: bytes) -> str:
    digest = _md5(data)
    return f"/Res/{digest[0]}/{digest}.{len(data)}"


@pytest.fixture
def server():
    made: list[Server] = []

    def make(objects: dict[str, bytes], *, keepalive: bool = False) -> Server:
        s = Server(objects, keepalive=keepalive)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


# ---- Source plan flags -----------------------------------------------------------------------


def test_nte_and_tof_plans_mark_pak_archives_streamable():
    with zipfile.ZipFile(io.BytesIO((FIX / "nte_ResList.bin.zip").read_bytes())) as zf:
        nte_xml = nte.decode_container(zf.read("ResList.bin"), "3000001")
    nte_plan = nte.plan_from_xml(nte_xml, RES_ROOT, "1.4.9")
    assert nte_plan.archives
    assert all(a.unwrap == ("slices",) and a.stream is True for a in nte_plan.archives)
    assert all(dd._is_streamed_archive(a) for a in nte_plan.archives)

    tof_xml = (FIX / "tof_reslist.xml").read_text(encoding="utf-8")
    tof_plan = tof.plan_from_xml(tof_xml, "6.4.3", 10)
    assert tof_plan.archives
    assert all(a.unwrap == ("slices",) and a.stream is True for a in tof_plan.archives)
    assert all(dd._is_streamed_archive(a) for a in tof_plan.archives)


# ---- Fresh install & coalescing --------------------------------------------------------------


def test_fresh_install_fetches_only_listed_pak_slices_and_skips_unused_bytes(server, tmp_path):
    """Models NTE's sparse Pak (169 MB container, only 6 MB of base-tag entries)."""
    utoc = b"UTOC" * 500  # 2,000 B
    ucas = b"UCAS" * 4000  # 16,000 B
    blob, pak_xml, spans = _build_pak(
        [
            ("Client/Content/PatchPaks/global.utoc", utoc, 128),
            ("Client/Content/PatchPaks/global.ucas", ucas, 120_000),
        ],
        leading_pad=8_000,
        trailing_pad=200_000,
    )
    xml = _reslist_xml([pak_xml])
    plan = nte.plan_from_xml(xml, RES_ROOT, "1.5.0")
    s = server({_obj_route(blob): blob})
    local = _point_to_server(plan, s.url)

    events: list[Event] = []
    dest = tmp_path / "game"
    result = dd.sync(local, dest, emit=events.append)

    assert result == {"downloaded": 1, "skipped": 0}
    assert (dest / "Client/Content/PatchPaks/global.utoc").read_bytes() == utoc
    assert (dest / "Client/Content/PatchPaks/global.ucas").read_bytes() == ucas
    assert not (dest / dd.DL_DIR).exists()

    # Only the two listed member byte ranges were fetched; the 328 KB of padding was never sent.
    assert s.ranges
    assert s.bytes_served == len(utoc) + len(ucas)
    assert s.bytes_served < len(blob) // 10
    assert result.fetched_bytes == s.bytes_served
    assert sorted((a, b) for _, a, b in s.ranges) == sorted(
        (off, off + sz - 1) for off, sz in spans.values()
    )
    assert any(e.kind == "progress" for e in events)

    # Receipt records verified="members" and declared_md5 (whole container was not read).
    record_path = dest / dd.STATE_DIR / f"{local.archives[0].name}.done"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["verified"] == "members"
    assert record["declared_md5"] == _md5(blob)
    assert "md5" not in record

    # Repeat sync is idempotent and makes zero requests.
    before = len(s.requests)
    assert dd.sync(local, dest) == {"downloaded": 0, "skipped": 1}
    assert len(s.requests) == before


def test_fresh_install_coalesces_adjacent_pak_entries_across_small_headers(server, tmp_path):
    """Adjacent entries with small per-entry headers coalesce; large gaps are skipped."""
    entries = [(f"data/f{i}.bin", bytes([i]) * 2048, 200) for i in range(10)]
    entries.append(("data/far.bin", b"F" * 4096, 80_000))
    blob, pak_xml, _spans = _build_pak(entries, leading_pad=512, trailing_pad=40_000)
    plan = nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1.5.0")
    s = server({_obj_route(blob): blob})
    local = _point_to_server(plan, s.url)

    dest = tmp_path / "game"
    dd.sync(local, dest, workers=1)

    for name, payload, _ in entries:
        assert (dest / name).read_bytes() == payload
    # 10 adjacent entries coalesce into 1 range, plus 1 range for data/far.bin = 2 total requests.
    assert len(s.ranges) == 2
    assert s.bytes_served < len(blob) - 100_000


# ---- Update, resume & repair -----------------------------------------------------------------


def test_update_fetches_only_changed_and_added_members_and_prunes_dropped(server, tmp_path):
    keep1 = b"K1" * 10_000
    # Keep keep2 small (< 4 KiB) between change.bin and added.bin to prove we never coalesce across
    # a skipped member.
    keep2 = b"K2" * 250
    old_change = b"OLD" * 4_000
    new_change = b"NEW" * 4_000
    dropped = b"DROP" * 3_000
    added = b"ADD" * 2_000

    blob1, xml1, _ = _build_pak(
        [
            ("a/keep1.bin", keep1, 150),
            ("a/change.bin", old_change, 150),
            ("a/keep2.bin", keep2, 150),
            ("a/drop.bin", dropped, 150),
        ]
    )
    blob2, xml2, spans2 = _build_pak(
        [
            ("a/keep1.bin", keep1, 150),
            ("a/change.bin", new_change, 150),
            ("a/keep2.bin", keep2, 150),
            ("a/added.bin", added, 150),
        ]
    )
    s = server({_obj_route(blob1): blob1, _obj_route(blob2): blob2})
    plan1 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([xml1], version="1.0"), RES_ROOT, "1.0"), s.url
    )
    plan2 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([xml2], version="2.0"), RES_ROOT, "2.0"), s.url
    )

    dest = tmp_path / "game"
    dd.sync(plan1, dest)
    keep1_mtime = (dest / "a/keep1.bin").stat().st_mtime_ns
    keep2_mtime = (dest / "a/keep2.bin").stat().st_mtime_ns
    old_done = dest / dd.STATE_DIR / f"{plan1.archives[0].name}.done"
    assert old_done.is_file()

    ranges_before = len(s.ranges)
    bytes_before = s.bytes_served
    res = dd.sync(plan2, dest)

    assert res == {"downloaded": 1, "skipped": 0}
    assert (dest / "a/keep1.bin").read_bytes() == keep1
    assert (dest / "a/keep2.bin").read_bytes() == keep2
    assert (dest / "a/change.bin").read_bytes() == new_change
    assert (dest / "a/added.bin").read_bytes() == added
    assert not (dest / "a/drop.bin").exists()
    assert not old_done.exists()

    # Unchanged files were never rewritten and their byte ranges were never requested.
    assert (dest / "a/keep1.bin").stat().st_mtime_ns == keep1_mtime
    assert (dest / "a/keep2.bin").stat().st_mtime_ns == keep2_mtime
    v2_ranges = [(a, b) for _, a, b in s.ranges[ranges_before:]]
    assert sorted(v2_ranges) == sorted(
        [
            (spans2["a/change.bin"][0], spans2["a/change.bin"][0] + len(new_change) - 1),
            (spans2["a/added.bin"][0], spans2["a/added.bin"][0] + len(added) - 1),
        ]
    )
    assert s.bytes_served - bytes_before == len(new_change) + len(added)
    assert res.fetched_bytes == len(new_change) + len(added)


def test_update_where_all_remaining_members_match_fetches_zero_bytes(server, tmp_path):
    keep = b"UNCHANGED" * 1000
    dropped = b"GONE" * 500
    blob1, xml1, _ = _build_pak([("a/keep.bin", keep, 64), ("a/drop.bin", dropped, 64)])
    blob2, xml2, _ = _build_pak([("a/keep.bin", keep, 128)], leading_pad=1024)
    s = server({_obj_route(blob1): blob1, _obj_route(blob2): blob2})
    plan1 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([xml1], version="1"), RES_ROOT, "1"), s.url
    )
    plan2 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([xml2], version="2"), RES_ROOT, "2"), s.url
    )

    dest = tmp_path / "game"
    dd.sync(plan1, dest)
    req_before = len(s.requests)
    bytes_before = s.bytes_served

    res = dd.sync(plan2, dest)
    assert res == {"downloaded": 1, "skipped": 0}
    assert len(s.requests) == req_before
    assert s.bytes_served == bytes_before
    assert res.fetched_bytes == 0
    assert (dest / "a/keep.bin").read_bytes() == keep
    assert not (dest / "a/drop.bin").exists()


def test_repair_refetches_only_corrupted_pak_member(server, tmp_path):
    a_data = b"A" * 8000
    b_data = b"B" * 8000
    c_data = b"C" * 8000
    blob, pak_xml, spans = _build_pak(
        [("a.bin", a_data, 100), ("b.bin", b_data, 100), ("c.bin", c_data, 100)]
    )
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    dd.sync(plan, dest)
    a_mtime = (dest / "a.bin").stat().st_mtime_ns
    c_mtime = (dest / "c.bin").stat().st_mtime_ns

    # Corrupt b.bin on disk (same size, wrong bytes).
    (dest / "b.bin").write_bytes(b"X" * len(b_data))
    ranges_before = len(s.ranges)
    bytes_before = s.bytes_served

    dd.sync(plan, dest)
    assert (dest / "b.bin").read_bytes() == b_data
    assert (dest / "a.bin").stat().st_mtime_ns == a_mtime
    assert (dest / "c.bin").stat().st_mtime_ns == c_mtime
    assert s.ranges[ranges_before:] == [
        (_obj_route(blob), spans["b.bin"][0], spans["b.bin"][0] + len(b_data) - 1)
    ]
    assert s.bytes_served - bytes_before == len(b_data)


def test_zero_byte_member_installs_without_invalid_range_request(server, tmp_path):
    data = b"CONTENT" * 500
    blob, pak_xml, spans = _build_pak([("empty.bin", b"", 64), ("real.bin", data, 64)])
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    dd.sync(plan, dest)
    assert (dest / "empty.bin").read_bytes() == b""
    assert (dest / "real.bin").read_bytes() == data
    assert s.ranges == [
        (_obj_route(blob), spans["real.bin"][0], spans["real.bin"][0] + len(data) - 1)
    ]


# ---- Fallback cases --------------------------------------------------------------------------


def test_fallback_to_whole_download_when_server_ignores_range(server, tmp_path):
    a_data = b"ALPHA" * 400
    b_data = b"BETA" * 400
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 50_000)])
    s = server({_obj_route(blob): blob})
    s.ignore_range = True
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    dd.sync(plan, dest, workers=1)
    assert (dest / "a.bin").read_bytes() == a_data
    assert (dest / "b.bin").read_bytes() == b_data
    assert s.ranges == []
    # Range was attempted first (answered 200), then whole-file download succeeded.
    assert len(s.requests) == 2
    # Whole-file fallback verified the container's own md5.
    record = json.loads((dest / dd.STATE_DIR / f"{plan.archives[0].name}.done").read_text())
    assert record["md5"] == _md5(blob)
    assert "verified" not in record


def test_fallback_to_whole_download_when_range_returns_corrupt_member_bytes(tmp_path):
    """If a ranged response fails a member's checksum, fall back to the whole container."""
    a_data = b"GOOD_A" * 500
    b_data = b"GOOD_B" * 500
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 20_000)])
    route = _obj_route(blob)
    seen_range = 0
    seen_full = 0

    class BrokenRangeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal seen_range, seen_full
            if self.path != route:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                seen_range += 1
                first, _, last = rng[6:].partition("-")
                start, end = int(first), int(last)
                # Return corrupted bytes of the exact requested length.
                corrupt = bytes(b ^ 0xFF for b in blob[start : end + 1])
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(blob)}")
                self.send_header("Content-Length", str(len(corrupt)))
                self.end_headers()
                self.wfile.write(corrupt)
                return
            seen_full += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), BrokenRangeHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), url)
        dest = tmp_path / "game"
        dd.sync(plan, dest, workers=1)
        assert seen_range >= 1
        assert seen_full == 1
        assert (dest / "a.bin").read_bytes() == a_data
        assert (dest / "b.bin").read_bytes() == b_data
        record = json.loads((dest / dd.STATE_DIR / f"{plan.archives[0].name}.done").read_text())
        assert record["md5"] == _md5(blob)
    finally:
        srv.shutdown()
        srv.server_close()


def test_corrupt_member_on_both_range_and_whole_download_fails_and_writes_nothing(server, tmp_path):
    a_data = b"VALID_A" * 400
    b_data = b"ACTUAL_B" * 400
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 10_000)])
    # Corrupt b.bin's manifest md5 while keeping Pak md5 valid so both paths must reject it.
    bad_xml = pak_xml.replace(_md5(b_data), "0" * 32)
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([bad_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "game"
    with pytest.raises(dd.DirectError):
        dd.sync(plan, dest, workers=1)

    assert len(s.ranges) >= 1  # Range path ran first and fell back to whole download
    assert not (dest / "a.bin").exists()
    assert not (dest / "b.bin").exists()
    assert not list(dest.rglob("*.part"))
    assert not list((dest / dd.DL_DIR).glob("slices-*")) if (dest / dd.DL_DIR).exists() else True


def test_fallback_when_content_range_total_mismatches_manifest_pak_size(server, tmp_path):
    """If the server's Content-Range total disagrees with Pak filesize, fall back and reject."""
    a_data = b"HELLO" * 400
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 100)])
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)
    arc = plan.archives[0]
    wrong_size_arc = dataclasses.replace(
        arc, source=dataclasses.replace(arc.source, size=len(blob) + 1)
    )
    bad_plan = dataclasses.replace(plan, archives=(wrong_size_arc,))

    dest = tmp_path / "game"
    with pytest.raises(dd.DirectError):
        dd.sync(bad_plan, dest, workers=1)
    assert len(s.ranges) == 1  # Range probe saw /len(blob) != len(blob)+1 and fell back
    assert not (dest / "a.bin").exists()


def test_fallback_when_member_has_no_checksum_unknown_layout(server, tmp_path):
    data = b"UNHASHED" * 400
    blob = b"PAD!" + data + b"TAIL" * 2000
    s = server({"/pak": blob})
    arc = dd.Archive(
        "pak-nohash",
        dd.RemoteFile("pak-nohash", s.url + "/pak", len(blob), md5=_md5(blob)),
        unwrap=("slices",),
        members=(dd.Member("a.bin", 4, len(data)),),  # no md5 and no crc32
        stream=True,
    )
    assert dd._is_streamed_archive(arc) is False
    dest = tmp_path / "game"
    dd.sync(dd.Plan("T", "1", archives=(arc,)), dest)
    assert (dest / "a.bin").read_bytes() == data
    assert s.ranges == []


def test_fallback_when_whole_sha256_declared(server, tmp_path):
    data = b"SIGNED" * 400
    blob = b"PAD!" + data + b"TAIL" * 2000
    s = server({"/pak": blob})
    arc = dd.Archive(
        "pak-sha256",
        dd.RemoteFile(
            "pak-sha256", s.url + "/pak", len(blob), md5=_md5(blob), sha256=_sha256(blob)
        ),
        unwrap=("slices",),
        members=(dd.Member("a.bin", 4, len(data), md5=_md5(data)),),
        stream=True,
    )
    assert dd._is_streamed_archive(arc) is False
    dest = tmp_path / "game"
    dd.sync(dd.Plan("T", "1", archives=(arc,)), dest)
    assert (dest / "a.bin").read_bytes() == data
    assert s.ranges == []


# ---- Mirrors (#2118), redirect guard, security & cancellation --------------------------------


def test_streamed_slices_failover_to_mirror_and_enforce_redirect_guard(tmp_path, monkeypatch):
    data = b"MIRROR_SLICE" * 500
    blob, pak_xml, spans = _build_pak([("a.bin", data, 100)], trailing_pad=30_000)
    hits: list[str] = []

    class MirrorHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            hits.append(self.path)
            port = self.server.server_address[1]
            if self.path == "/primary/pak":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/mirror/pak":
                rng = self.headers.get("Range")
                assert rng and rng.startswith("bytes=")
                first, _, last = rng[6:].partition("-")
                start, end = int(first), int(last)
                body = blob[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(blob)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/bad-redirect":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port}/mirror/pak")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MirrorHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(dl, "_sleep", lambda *a, **k: None)
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        plan = nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1")
        arc = plan.archives[0]
        guard = lambda url: urllib.parse.urlparse(url).hostname == "127.0.0.1"  # noqa: E731

        # 1) Primary 503 -> mirror serves 206 Range; .done records canonical primary URL.
        arc_mirror = dataclasses.replace(
            arc,
            source=dataclasses.replace(
                arc.source, url=f"{base}/primary/pak", mirrors=(f"{base}/mirror/pak",)
            ),
        )
        dest = tmp_path / "game"
        events: list[Event] = []
        dd.sync(
            dataclasses.replace(plan, archives=(arc_mirror,), redirect_allowed=guard),
            dest,
            emit=events.append,
            workers=1,
        )
        assert (dest / "a.bin").read_bytes() == data
        assert "/mirror/pak" in hits
        assert any(e.kind == "log" and "backup host" in e.message for e in events)
        record = json.loads((dest / dd.STATE_DIR / f"{arc.name}.done").read_text())
        assert record["url"] == f"{base}/primary/pak"
        assert record["verified"] == "members"

        # 2) Redirect to disallowed host fails cleanly without fallback or mirror retry.
        hits.clear()
        arc_redir = dataclasses.replace(
            arc,
            source=dataclasses.replace(
                arc.source, url=f"{base}/bad-redirect", mirrors=(f"{base}/mirror/pak",)
            ),
        )
        dest2 = tmp_path / "game2"
        with pytest.raises(dd.DirectError, match="disallowed"):
            dd.sync(
                dataclasses.replace(plan, archives=(arc_redir,), redirect_allowed=guard),
                dest2,
                workers=1,
            )
        assert not (dest2 / "a.bin").exists()
        assert hits == ["/bad-redirect"]  # no mirror retry and no whole-file fallback
    finally:
        srv.shutdown()
        srv.server_close()


def test_streamed_slices_refuses_symlink_in_dest_before_fetching(server, tmp_path):
    data = b"NEW" * 200
    blob, pak_xml, _ = _build_pak([("data/save.bin", data, 64)])
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    dest = tmp_path / "install"
    outside = tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (outside / "save.bin").write_bytes(b"OLD")
    (dest / "data").symlink_to(outside, target_is_directory=True)

    with pytest.raises(dd.InstallPathError, match="symlink"):
        dd.sync(plan, dest)
    assert s.requests == []
    assert (outside / "save.bin").read_bytes() == b"OLD"


def test_streamed_slices_cancel_stops_without_fallback_and_writes_nothing(server, tmp_path):
    """Cancellation mid-stream raises Cancelled without falling back to whole download."""
    a_data = b"CANCEL_A" * 500
    b_data = b"CANCEL_B" * 500
    blob, pak_xml, _ = _build_pak([("a.bin", a_data, 64), ("b.bin", b_data, 20_000)])
    s = server({_obj_route(blob): blob})
    plan = _point_to_server(nte.plan_from_xml(_reslist_xml([pak_xml]), RES_ROOT, "1"), s.url)

    class _CancelMidStream(Cancel):
        @property
        def cancelled(self) -> bool:
            if s.ranges:
                self.cancel()
            return super().cancelled

    cancel = _CancelMidStream()
    fallback_calls = 0
    real_dl = dd._download_remote

    def spy_dl(*args, **kwargs):
        nonlocal fallback_calls
        fallback_calls += 1
        return real_dl(*args, **kwargs)

    dest = tmp_path / "game"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dd, "_download_remote", spy_dl)
        with pytest.raises(Cancelled):
            dd.sync(plan, dest, cancel=cancel, workers=1)
    assert fallback_calls == 0
    assert len(s.requests) == 1  # stopped inside span 1; no second span and no whole fallback
    assert len(s.ranges) == 1
    assert not (dest / "a.bin").exists()
    assert not (dest / "b.bin").exists()


# ---- Nearest neighbouring cases --------------------------------------------------------------


def _hdiff_inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("lastdiff_inputs_2120", PATCHES / "inputs.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.inputs()


def test_neighbour_lastdiff_and_pak_ranges_work_together_without_chaining(server, tmp_path):
    """#1961/#1962 lastdiff.bin patches loose <Res> files; <Pak> updates via Range requests."""
    inputs = _hdiff_inputs()
    old_loose = inputs["small-old.bin"]
    new_loose = inputs["small-new.bin"]
    patch_bytes = (PATCHES / "p-small.hdiff").read_bytes()

    keep_mem = b"KEEP_MEM" * 2000
    old_mem = b"OLD_MEM" * 1000
    new_mem = b"NEW_MEM" * 1000

    pak1, pak1_xml, _ = _build_pak([("p/keep.bin", keep_mem, 100), ("p/ch.bin", old_mem, 100)])
    pak2, pak2_xml, spans2 = _build_pak([("p/keep.bin", keep_mem, 100), ("p/ch.bin", new_mem, 100)])

    patch_xml = (
        '<?xml version="1.0" ?>\n<PatchList>'
        f'<Patch oldfile="{_md5(old_loose)}.{len(old_loose)}" '
        f'newfile="{_md5(new_loose)}.{len(new_loose)}" '
        f'patch="{_md5(patch_bytes)}.{len(patch_bytes)}" v="aaaaaa"/>'
        "</PatchList>"
    )
    s = server(
        {
            _obj_route(old_loose): old_loose,
            _obj_route(new_loose): new_loose,
            _obj_route(patch_bytes): patch_bytes,
            _obj_route(pak1): pak1,
            _obj_route(pak2): pak2,
        }
    )
    p1 = _point_to_server(
        nte.plan_from_xml(
            _reslist_xml([pak1_xml], files=[("Data/loose.bin", old_loose)], version="1"),
            RES_ROOT,
            "1",
        ),
        s.url,
    )
    p2 = _point_to_server(
        nte.plan_from_xml(
            _reslist_xml([pak2_xml], files=[("Data/loose.bin", new_loose)], version="2"),
            RES_ROOT,
            "2",
            patches=patch_xml,
        ),
        s.url,
    )

    dest = tmp_path / "game"
    dd.sync(p1, dest)
    reqs_before = len(s.requests)
    ranges_before = len(s.ranges)

    # 1) lastdiff.apply patches the loose file via HDIFF13 (no chaining).
    outcome = lastdiff.apply(p2, dest)
    assert outcome.applied == 1
    assert (dest / "Data/loose.bin").read_bytes() == new_loose

    # 2) dd.sync skips the already-patched loose file and Range-fetches ONLY p/ch.bin.
    res = dd.sync(p2, dest)
    assert res == {"downloaded": 1, "skipped": 1}
    assert (dest / "p/keep.bin").read_bytes() == keep_mem
    assert (dest / "p/ch.bin").read_bytes() == new_mem
    assert _obj_route(new_loose) not in s.requests[reqs_before:]
    assert s.ranges[ranges_before:] == [
        (_obj_route(pak2), spans2["p/ch.bin"][0], spans2["p/ch.bin"][0] + len(new_mem) - 1)
    ]


def test_neighbour_version_bump_reuses_streamed_pak_via_directslices(server, tmp_path):
    """An unchanged streamed <Pak> across a version bump reuses its receipt with 0 requests."""
    data = b"STABLE" * 1000
    blob, pak_xml, _ = _build_pak([("a/stable.bin", data, 100)], trailing_pad=10_000)
    s = server({_obj_route(blob): blob})
    p1 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([pak_xml], version="1.0"), RES_ROOT, "1.0"), s.url
    )
    p2 = _point_to_server(
        nte.plan_from_xml(_reslist_xml([pak_xml], version="1.1"), RES_ROOT, "1.1"), s.url
    )

    dest = tmp_path / "game"
    dd.sync(p1, dest)
    reqs_before = len(s.requests)

    assert dd.sync(p2, dest) == {"downloaded": 0, "skipped": 1}
    assert len(s.requests) == reqs_before
    record = json.loads((dest / dd.STATE_DIR / f"{p2.archives[0].name}.done").read_text())
    assert record["version"] == "1.1"
    assert record["verified"] == "members"


def test_neighbour_later_pack_member_owner_is_preserved_and_not_fetched(server, tmp_path):
    """A resumed earlier streamed Pak does not overwrite or fetch a file owned by a later Pak."""
    old_shared = b"EARLY" * 500
    new_shared = b"LATER" * 500
    only_early = b"ONLY1" * 500

    blob1, _, spans1 = _build_pak([("shared.bin", old_shared, 64), ("early.bin", only_early, 64)])
    blob2, _, _ = _build_pak([("shared.bin", new_shared, 64)])
    s = server({"/p1": blob1, "/p2": blob2})

    arc1 = dd.Archive(
        "pak-1",
        dd.RemoteFile("pak-1", s.url + "/p1", len(blob1), md5=_md5(blob1)),
        unwrap=("slices",),
        members=(
            dd.Member("shared.bin", spans1["shared.bin"][0], len(old_shared), md5=_md5(old_shared)),
            dd.Member("early.bin", spans1["early.bin"][0], len(only_early), md5=_md5(only_early)),
        ),
        stream=True,
    )
    arc2 = dd.Archive(
        "pak-2",
        dd.RemoteFile("pak-2", s.url + "/p2", len(blob2), md5=_md5(blob2)),
        unwrap=("slices",),
        members=(dd.Member("shared.bin", 256 + 64, len(new_shared), md5=_md5(new_shared)),),
        stream=True,
    )

    dest = tmp_path / "game"
    # Install only arc2 first (simulating a resumed sync where arc1 is missing).
    dd.sync(dd.Plan("T", "1", archives=(arc2,)), dest)
    assert (dest / "shared.bin").read_bytes() == new_shared

    ranges_before = len(s.ranges)
    dd.sync(dd.Plan("T", "1", archives=(arc1, arc2)), dest)
    assert (dest / "shared.bin").read_bytes() == new_shared  # later pack wins
    assert (dest / "early.bin").read_bytes() == only_early
    # Only early.bin was fetched from /p1; shared.bin's range was never requested.
    assert s.ranges[ranges_before:] == [
        ("/p1", spans1["early.bin"][0], spans1["early.bin"][0] + len(only_early) - 1)
    ]


def test_multi_pak_parallel_ranges_with_shared_pool(server, tmp_path):
    """Multiple streamed Paks with distant spans run in parallel through _sync_archives."""
    pak1_entries = [(f"p1/f{i}.bin", bytes([i + 1]) * 4000, 10_000) for i in range(4)]
    pak2_entries = [(f"p2/g{i}.bin", bytes([i + 10]) * 4000, 10_000) for i in range(4)]
    blob1, xml1, _ = _build_pak(pak1_entries, leading_pad=20_000, trailing_pad=20_000)
    blob2, xml2, _ = _build_pak(pak2_entries, leading_pad=20_000, trailing_pad=20_000)
    s = server({_obj_route(blob1): blob1, _obj_route(blob2): blob2}, keepalive=True)
    plan = _point_to_server(
        nte.plan_from_xml(_reslist_xml([xml1, xml2], version="1.0"), RES_ROOT, "1.0"), s.url
    )

    dest = tmp_path / "game"
    res = dd.sync(plan, dest, workers=4)
    assert res == {"downloaded": 2, "skipped": 0}
    for name, payload, _ in pak1_entries + pak2_entries:
        assert (dest / name).read_bytes() == payload
    assert len(s.ranges) == 8
    assert s.bytes_served == 8 * 4000
    assert res.fetched_bytes == s.bytes_served


def test_crc32_only_member_checksum_verified_and_skips_on_second_pass(server, tmp_path):
    """A slices member guarded only by crc32 (no md5) is still verified and skipped on update."""
    import zlib

    a_data = b"CRC_A" * 500
    b_data = b"CRC_B" * 500
    blob, _, spans = _build_pak([("a.bin", a_data, 100), ("b.bin", b_data, 10_000)])
    crc_a = f"{zlib.crc32(a_data) & 0xFFFFFFFF:08X}"
    crc_b = f"{zlib.crc32(b_data) & 0xFFFFFFFF:08X}"
    s = server({"/pak": blob})
    arc = dd.Archive(
        "pak-crc",
        dd.RemoteFile("pak-crc", s.url + "/pak", len(blob), md5=_md5(blob)),
        unwrap=("slices",),
        members=(
            dd.Member("a.bin", spans["a.bin"][0], len(a_data), crc32=crc_a),
            dd.Member("b.bin", spans["b.bin"][0], len(b_data), crc32=crc_b),
        ),
        stream=True,
    )
    dest = tmp_path / "game"
    (dest / "a.bin").parent.mkdir(parents=True, exist_ok=True)
    (dest / "a.bin").write_bytes(a_data)  # already current via crc32
    (dest / "b.bin").write_bytes(b"X" * len(b_data))  # same size, wrong crc32 -> must refetch
    dd.sync(dd.Plan("T", "1", archives=(arc,)), dest)
    assert (dest / "b.bin").read_bytes() == b_data
    assert s.ranges == [("/pak", spans["b.bin"][0], spans["b.bin"][0] + len(b_data) - 1)]
