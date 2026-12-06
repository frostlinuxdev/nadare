# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2117: Kuro per-chunk Range repair of large paks."""

from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import threading
import urllib.parse
from collections.abc import Callable
from pathlib import Path

import pytest

from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled, Event
from nadare.core.sources import pgr, wuwa

FIXTURES = Path(__file__).parent / "fixtures" / "catalog"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _make_chunks(payload: bytes, chunk_size: int) -> tuple[dd.FileChunk, ...]:
    chunks: list[dd.FileChunk] = []
    for start in range(0, len(payload), chunk_size):
        end = min(len(payload), start + chunk_size) - 1
        chunks.append(dd.FileChunk(start=start, end=end, md5=_md5(payload[start : end + 1])))
    return tuple(chunks)


def _corrupt_slice(data: bytes, start: int, end: int) -> bytes:
    buf = bytearray(data)
    buf[start] ^= 0xFF
    if end > start:
        buf[end] ^= 0x55
    return bytes(buf)


def _fetch_from(routes: dict[str, bytes]):
    def fetch(url: str, headers=None) -> bytes:
        if url not in routes:
            raise dd.DirectError(f"HTTP 404 for {url}")
        return routes[url]

    return fetch


class _RangeServer:
    """Local HTTP/1.1 fixture server recording every request and its Range header."""

    def __init__(self, handler_fn: Callable[[http.server.BaseHTTPRequestHandler], None]) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self._lock = threading.Lock()
        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                rng = self.headers.get("Range")
                with server_ref._lock:
                    server_ref.requests.append((path, rng))
                handler_fn(self)

        self._srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._srv.daemon_threads = True
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    @property
    def port(self) -> int:
        return int(self._srv.server_address[1])

    def __enter__(self) -> _RangeServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _send_bytes(
    handler: http.server.BaseHTTPRequestHandler,
    body: bytes,
    *,
    status: int = 200,
    extra_headers: dict[str, str] | None = None,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    for key, val in (extra_headers or {}).items():
        handler.send_header(key, val)
    handler.end_headers()
    handler.wfile.write(body)


def _serve_range_or_full(
    handler: http.server.BaseHTTPRequestHandler,
    payload: bytes,
    *,
    support_range: bool = True,
    range_body_override: Callable[[int, int, bytes], bytes] | None = None,
) -> None:
    rng = handler.headers.get("Range")
    if support_range and rng and rng.startswith("bytes="):
        spec = rng.removeprefix("bytes=")
        start_s, _, end_s = spec.partition("-")
        start = int(start_s)
        end = int(end_s) if end_s else len(payload) - 1
        chunk = payload[start : end + 1]
        if range_body_override is not None:
            chunk = range_body_override(start, end, chunk)
        _send_bytes(
            handler,
            chunk,
            status=206,
            extra_headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
        )
        return
    _send_bytes(handler, payload, status=200)


# ---------------------------------------------------------------------------
# 1. Recorded fixture parsing: WuWa bundle, WuWa legacy, and PGR
# ---------------------------------------------------------------------------


def test_wuwa_bundle_fixture_parses_chunk_infos():
    """Recorded WuWa 3.8.0 bundle indexFile entries populate RemoteFile.chunks."""
    cdn = "https://hw-pcdownload-qcloud.aki-game.net/"
    bundle_index = {
        "cdnList": [
            {"P": 13416, "url": cdn},
            {"P": 7276, "url": "https://hw-pcdownload-aws.aki-game.net/"},
        ],
        "config": {"experiment": {"res_check": {"fileChunkCheckSwitch": "1"}}},
        "resourcePacks": {
            "common": {
                "version": "3.8.0",
                "indexFile": "launcher/G153/3.8.0/common/indexFile.json",
                "baseUrl": "launcher/G153/3.8.0/zip/",
            },
        },
        "bundles": {"HD": {"resourcePacks": ["common"]}},
    }
    routes = {
        wuwa.BUNDLE_INDEX_URL: json.dumps(bundle_index).encode(),
        cdn + "launcher/G153/3.8.0/common/indexFile.json": (
            FIXTURES / "wuwa_bundle_indexFile.json"
        ).read_bytes(),
    }

    plan = wuwa.resolve(_fetch_from(routes), quality="hd")
    by_path = {rf.path: rf for rf in plan.files}

    assert by_path["Wuthering Waves.exe"].chunks == ()
    pak18 = by_path["Client/Content/Paks/pakchunk18-WindowsNoEditor.pak"]
    assert pak18.chunks == (
        dd.FileChunk(0, 104_857_599, "4911583fdc54cad1bb110c77f2ddde7e"),
        dd.FileChunk(104_857_600, 105_427_117, "4c02c0d477b886ba5ebce3f6a3c44edd"),
    )
    pak20 = by_path["Client/Content/Paks/pakchunk20-WindowsNoEditor.pak"]
    assert len(pak20.chunks) == 3
    assert pak20.chunks[0] == dd.FileChunk(0, 104_857_599, "bf313a24be0a8a9fa58d4b449ac1945f")
    assert pak20.chunks[-1] == dd.FileChunk(
        209_715_200, 311_104_078, "c9d127b7c2704cad1cb976f487726194"
    )


def test_wuwa_legacy_and_pgr_fixtures_parse_chunk_infos():
    """Both legacy WuWa and PGR indexFiles carry the same chunkInfos schema."""
    wuwa_idx = json.loads((FIXTURES / "wuwa_index.json").read_text())
    wuwa_cfg = wuwa_idx["default"]["config"]
    wuwa_cdn = "https://hw-pcdownload-aws.aki-game.net/"
    wuwa_plan = wuwa.resolve_legacy(
        _fetch_from(
            {
                wuwa.INDEX_URL: json.dumps(wuwa_idx).encode(),
                wuwa_cdn + wuwa_cfg["indexFile"]: (FIXTURES / "wuwa_indexFile.json").read_bytes(),
            }
        )
    )
    wuwa_by_path = {rf.path: rf for rf in wuwa_plan.files}
    assert wuwa_by_path["Wuthering Waves.exe"].chunks == ()
    assert len(wuwa_by_path["Client/Binaries/Win64/Client-Win64-Shipping.exe"].chunks) == 2

    pgr_idx = json.loads((FIXTURES / "pgr_index.json").read_text())
    pgr_cfg = pgr_idx["default"]["config"]
    pgr_cdn = "https://zspms-txcdn-gamestarter.kurogame.net/"
    pgr_plan = pgr.resolve(
        _fetch_from(
            {
                pgr.index_url(): json.dumps(pgr_idx).encode(),
                pgr_cdn + pgr_cfg["indexFile"]: (FIXTURES / "pgr_indexFile.json").read_bytes(),
            }
        )
    )
    pgr_by_path = {rf.path: rf for rf in pgr_plan.files}
    assert pgr_by_path["PGR.exe"].chunks == ()
    assert pgr_by_path["GameAssembly.dll"].chunks == (
        dd.FileChunk(0, 104_857_599, "e6deb2f2609d01108f93890d20c8e903"),
        dd.FileChunk(104_857_600, 170_116_103, "0b752401e228a7057ae7fe5980ab1d9c"),
    )


@pytest.mark.parametrize(
    "bad_chunks",
    [
        [],
        [{"start": 0, "end": 49, "md5": "a" * 32}],  # missing trailing chunk
        [
            {"start": 0, "end": 40, "md5": "a" * 32},
            {"start": 50, "end": 99, "md5": "b" * 32},  # gap
        ],
        [
            {"start": 0, "end": 60, "md5": "a" * 32},
            {"start": 50, "end": 99, "md5": "b" * 32},  # overlap
        ],
        [
            {"start": 0, "end": 49, "md5": "not-an-md5"},
            {"start": 50, "end": 99, "md5": "b" * 32},
        ],
        [
            {"start": 0, "end": 100, "md5": "a" * 32},  # past EOF
        ],
    ],
)
def test_incomplete_or_invalid_chunk_infos_ignored_cleanly(bad_chunks):
    """Incomplete or invalid chunkInfos drop to () instead of breaking plan resolution."""
    cdn = "https://hw-pcdownload-qcloud.aki-game.net/"
    bundle_index = {
        "cdnList": [{"P": 1, "url": cdn}],
        "resourcePacks": {
            "common": {
                "version": "3.8.0",
                "indexFile": "idx.json",
                "baseUrl": "zip/",
            }
        },
        "bundles": {"HD": {"resourcePacks": ["common"]}},
    }
    manifest = {
        "resource": [
            {
                "dest": "Client/Content/Paks/test.pak",
                "md5": "f" * 32,
                "size": 100,
                "chunkInfos": bad_chunks,
            }
        ]
    }
    plan = wuwa.resolve(
        _fetch_from(
            {
                wuwa.BUNDLE_INDEX_URL: json.dumps(bundle_index).encode(),
                cdn + "idx.json": json.dumps(manifest).encode(),
            }
        ),
        quality="hd",
    )
    assert plan.files[0].chunks == ()


# ---------------------------------------------------------------------------
# 2. Per-chunk Range repair behaviour
# ---------------------------------------------------------------------------


def test_one_bad_chunk_fetches_only_that_range(tmp_path):
    """One corrupt chunk in a right-sized pak fetches only that single byte range."""
    payload = b"".join(bytes([i + 1]) * 4096 for i in range(4))
    chunks = _make_chunks(payload, 4096)
    corrupt = _corrupt_slice(payload, chunks[2].start, chunks[2].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak0.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    with _RangeServer(lambda h: _serve_range_or_full(h, payload)) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak0.pak",
            f"{srv.base}/pak0.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        summary = dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == payload
    assert srv.requests == [("/pak0.pak", f"bytes={chunks[2].start}-{chunks[2].end}")]
    assert summary["downloaded"] == 1
    assert summary.fetched_bytes == 4096
    assert dd.plan_missing(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest) == ([], [])


def test_several_bad_chunks_fetches_only_bad_ranges(tmp_path):
    """Several corrupt chunks fetch only those ranges and preserve good chunks."""
    payload = b"".join(bytes([10 + i]) * 4096 for i in range(4))
    chunks = _make_chunks(payload, 4096)
    corrupt = _corrupt_slice(payload, chunks[0].start, chunks[0].end)
    corrupt = _corrupt_slice(corrupt, chunks[3].start, chunks[3].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak1.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    with _RangeServer(lambda h: _serve_range_or_full(h, payload)) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak1.pak",
            f"{srv.base}/pak1.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        summary = dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == payload
    assert srv.requests == [
        ("/pak1.pak", f"bytes={chunks[0].start}-{chunks[0].end}"),
        ("/pak1.pak", f"bytes={chunks[3].start}-{chunks[3].end}"),
    ]
    assert summary.fetched_bytes == 8192


def test_range_unsupported_falls_back_to_whole_download(tmp_path):
    """When the server ignores Range (HTTP 200), chunk repair falls back to whole download."""
    payload = b"".join(bytes([20 + i]) * 4096 for i in range(3))
    chunks = _make_chunks(payload, 4096)
    corrupt = _corrupt_slice(payload, chunks[1].start, chunks[1].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak2.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    with _RangeServer(lambda h: _serve_range_or_full(h, payload, support_range=False)) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak2.pak",
            f"{srv.base}/pak2.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == payload
    # First request tried Range (got 200), second request fetched the whole file without Range.
    assert srv.requests == [
        ("/pak2.pak", f"bytes={chunks[1].start}-{chunks[1].end}"),
        ("/pak2.pak", None),
    ]
    assert not pak.with_name(pak.name + ".nadare-new.part").exists()

    # Even if a broken proxy answers HTTP 200 with a Content-Range header and exact slice size,
    # non-206 must still be treated as RangeUnsupported and fall back cleanly.
    pak.write_bytes(corrupt)

    def bogus_200(h: http.server.BaseHTTPRequestHandler) -> None:
        if h.headers.get("Range"):
            _send_bytes(
                h,
                payload[chunks[1].start : chunks[1].end + 1],
                status=200,
                extra_headers={
                    "Content-Range": f"bytes {chunks[1].start}-{chunks[1].end}/{len(payload)}"
                },
            )
            return
        _send_bytes(h, payload, status=200)

    with _RangeServer(bogus_200) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak2.pak",
            f"{srv.base}/pak2.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == payload
    assert srv.requests == [
        ("/pak2.pak", f"bytes={chunks[1].start}-{chunks[1].end}"),
        ("/pak2.pak", None),
    ]


def test_repaired_chunk_still_bad_falls_back_to_whole_download(tmp_path):
    """When a Range-fetched chunk fails its chunk MD5, stop immediately and download whole."""
    payload = b"".join(bytes([30 + i]) * 4096 for i in range(4))
    chunks = _make_chunks(payload, 4096)
    # Corrupt two chunks so we prove per-chunk MD5 aborts right after the first bad chunk
    # without wasting another Range request on the second chunk.
    corrupt = _corrupt_slice(payload, chunks[0].start, chunks[0].end)
    corrupt = _corrupt_slice(corrupt, chunks[2].start, chunks[2].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak3.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        _serve_range_or_full(
            h,
            payload,
            support_range=True,
            range_body_override=lambda _s, _e, data: b"\x00" * len(data),
        )

    with _RangeServer(handler) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak3.pak",
            f"{srv.base}/pak3.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == payload
    assert srv.requests == [
        ("/pak3.pak", f"bytes={chunks[0].start}-{chunks[0].end}"),
        ("/pak3.pak", None),
    ]
    assert not pak.with_name(pak.name + ".nadare-new.part").exists()


def test_final_md5_mismatch_after_chunk_repair_falls_back_to_whole_download(tmp_path):
    """If chunks match their chunk MD5s but final whole-file MD5 fails, download whole."""
    good_payload = b"".join(bytes([40 + i]) * 4096 for i in range(3))
    stale_payload = b"".join(bytes([50 + i]) * 4096 for i in range(3))
    stale_chunks = _make_chunks(stale_payload, 4096)
    # Disk has stale_payload with chunk 1 corrupted; Range returns stale_payload's chunk 1
    # (passing chunk MD5) while full GET returns good_payload (matching whole-file MD5).
    corrupt_stale = _corrupt_slice(stale_payload, stale_chunks[1].start, stale_chunks[1].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak4.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt_stale)

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        if h.headers.get("Range"):
            _serve_range_or_full(h, stale_payload, support_range=True)
        else:
            _send_bytes(h, good_payload, status=200)

    with _RangeServer(handler) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak4.pak",
            f"{srv.base}/pak4.pak",
            size=len(good_payload),
            md5=_md5(good_payload),
            chunks=stale_chunks,
        )
        dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf,)), dest, workers=1)

    assert pak.read_bytes() == good_payload
    assert srv.requests == [
        ("/pak4.pak", f"bytes={stale_chunks[1].start}-{stale_chunks[1].end}"),
        ("/pak4.pak", None),
    ]


def test_no_chunk_infos_and_wrong_size_use_whole_download(tmp_path):
    """Without chunkInfos (or when disk size differs), today's whole download runs directly."""
    payload = b"".join(bytes([60 + i]) * 4096 for i in range(3))
    chunks = _make_chunks(payload, 4096)
    dest = tmp_path / "game"

    # Case A: right size, bad md5, no chunkInfos -> whole download, zero Range requests.
    pak_a = dest / "a.pak"
    pak_a.parent.mkdir(parents=True)
    pak_a.write_bytes(_corrupt_slice(payload, 0, 10))

    # Case B: wrong size on disk, even WITH chunkInfos -> whole download, zero Range requests.
    pak_b = dest / "b.pak"
    pak_b.write_bytes(payload[:-10])

    # Case C: right size, bad md5, but missing/incomplete chunks -> whole download, zero Ranges.
    pak_c = dest / "c.pak"
    pak_c.write_bytes(_corrupt_slice(payload, 0, 10))

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        _serve_range_or_full(h, payload, support_range=True)

    with _RangeServer(handler) as srv:
        rf_a = dd.RemoteFile("a.pak", f"{srv.base}/a.pak", size=len(payload), md5=_md5(payload))
        rf_b = dd.RemoteFile(
            "b.pak",
            f"{srv.base}/b.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        rf_c = dd.RemoteFile(
            "c.pak",
            f"{srv.base}/c.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks[:-1],  # missing last chunk
        )
        dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf_a, rf_b, rf_c)), dest, workers=1)

    assert pak_a.read_bytes() == payload
    assert pak_b.read_bytes() == payload
    assert pak_c.read_bytes() == payload
    assert srv.requests == [("/a.pak", None), ("/b.pak", None), ("/c.pak", None)]


def test_mirrors_and_redirect_guard_apply_to_range_requests(tmp_path, monkeypatch):
    """Range repair fails over to mirrors on 503 and refuses disallowed redirects."""
    payload = b"".join(bytes([70 + i]) * 4096 for i in range(3))
    chunks = _make_chunks(payload, 4096)
    corrupt = _corrupt_slice(payload, chunks[1].start, chunks[1].end)
    monkeypatch.setattr(dl, "_sleep", lambda *a, **k: None)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak_mirror.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        path = urllib.parse.urlparse(h.path).path
        port = h.server.server_address[1]
        if path == "/primary/pak.pak":
            _send_bytes(h, b"", status=503)
        elif path == "/mirror/pak.pak":
            _serve_range_or_full(h, payload, support_range=True)
        elif path == "/evil-redirect/pak.pak":
            h.send_response(302)
            h.send_header("Location", f"http://localhost:{port}/mirror/pak.pak")
            h.send_header("Content-Length", "0")
            h.end_headers()
        else:
            _send_bytes(h, b"", status=404)

    events: list[Event] = []
    guard = lambda u: urllib.parse.urlparse(u).hostname == "127.0.0.1"  # noqa: E731

    with _RangeServer(handler) as srv:
        # 1. Primary 503 -> mirror serves the single bad Range cleanly.
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak_mirror.pak",
            f"{srv.base}/primary/pak.pak",
            size=len(payload),
            md5=_md5(payload),
            mirrors=(f"{srv.base}/mirror/pak.pak",),
            chunks=chunks,
        )
        dd.sync(
            dd.Plan("wuwa", "3.8.0", files=(rf,), redirect_allowed=guard),
            dest,
            emit=events.append,
            workers=1,
        )
        assert pak.read_bytes() == payload
        expected_range = f"bytes={chunks[1].start}-{chunks[1].end}"
        assert ("/mirror/pak.pak", expected_range) in srv.requests
        assert all(rng == expected_range for _, rng in srv.requests)
        assert any(e.kind == "log" and "backup host" in e.message for e in events)

        # 2. Disallowed redirect on Range request is refused immediately (no fallback, no mirror).
        srv.requests.clear()
        pak_bad = dest / "Client/Content/Paks/pak_redir.pak"
        pak_bad.write_bytes(corrupt)
        rf_bad = dd.RemoteFile(
            "Client/Content/Paks/pak_redir.pak",
            f"{srv.base}/evil-redirect/pak.pak",
            size=len(payload),
            md5=_md5(payload),
            mirrors=(f"{srv.base}/mirror/pak.pak",),
            chunks=chunks,
        )
        with pytest.raises(dd.DirectError, match="disallowed"):
            dd.sync(
                dd.Plan("wuwa", "3.8.0", files=(rf_bad,), redirect_allowed=guard),
                dest,
                workers=1,
            )
        assert pak_bad.read_bytes() == corrupt
        assert srv.requests == [("/evil-redirect/pak.pak", expected_range)]
        assert not pak_bad.with_name(pak_bad.name + ".nadare-new.part").exists()


def test_cancel_mid_repair_leaves_no_file_counted_as_good(tmp_path):
    """Cancelling during the first repaired chunk leaves no half-written file counted as good."""
    payload = b"".join(bytes([80 + i]) * 4096 for i in range(4))
    chunks = _make_chunks(payload, 4096)
    corrupt = _corrupt_slice(payload, chunks[0].start, chunks[0].end)
    corrupt = _corrupt_slice(corrupt, chunks[2].start, chunks[2].end)

    dest = tmp_path / "game"
    pak = dest / "Client/Content/Paks/pak_cancel.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(corrupt)

    cancel = Cancel()
    changed = threading.Event()

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        # Trip cancellation before the first bad chunk's body goes out. Tripping it after
        # sending raced the client: on a slow runner the client could finish chunk 0 and
        # request chunk 2 before this server thread ran cancel().
        cancel.cancel()
        _serve_range_or_full(h, payload, support_range=True)

    with _RangeServer(handler) as srv:
        rf = dd.RemoteFile(
            "Client/Content/Paks/pak_cancel.pak",
            f"{srv.base}/pak_cancel.pak",
            size=len(payload),
            md5=_md5(payload),
            chunks=chunks,
        )
        plan = dd.Plan("wuwa", "3.8.0", files=(rf,))
        with pytest.raises(Cancelled):
            dd.sync(plan, dest, cancel=cancel, workers=1, changed=changed)

    assert not changed.is_set()
    assert pak.read_bytes() == corrupt
    assert not pak.with_name(pak.name + ".nadare-new.part").exists()
    # The file must still fail verification and remain in plan_missing.
    assert not dd._verify_remote(pak, rf)
    missing_files, _ = dd.plan_missing(plan, dest)
    assert [f.path for f in missing_files] == [rf.path]
    # Second bad chunk must never have been requested.
    assert srv.requests == [("/pak_cancel.pak", f"bytes={chunks[0].start}-{chunks[0].end}")]


# ---------------------------------------------------------------------------
# 3. Nearest neighbouring case: normal fresh install and update of a small file
# ---------------------------------------------------------------------------


def test_fresh_install_and_update_of_small_and_chunked_files(tmp_path):
    """Fresh install and normal update of a small file (and fresh chunked file) work unchanged."""
    small_v1 = b"exe version 1"
    small_v2 = b"exe version 2 updated"
    pak_data = b"".join(bytes([90 + i]) * 2048 for i in range(2))
    pak_chunks = _make_chunks(pak_data, 2048)

    files_served = {"/app.exe": small_v1, "/big.pak": pak_data}

    def handler(h: http.server.BaseHTTPRequestHandler) -> None:
        path = urllib.parse.urlparse(h.path).path
        _serve_range_or_full(h, files_served[path], support_range=True)

    dest = tmp_path / "game"
    with _RangeServer(handler) as srv:
        rf_small_v1 = dd.RemoteFile(
            "Wuthering Waves.exe", f"{srv.base}/app.exe", size=len(small_v1), md5=_md5(small_v1)
        )
        rf_pak = dd.RemoteFile(
            "Client/Content/Paks/big.pak",
            f"{srv.base}/big.pak",
            size=len(pak_data),
            md5=_md5(pak_data),
            chunks=pak_chunks,
        )
        # Fresh install: neither file exists -> normal whole-file downloads, zero Range requests.
        res1 = dd.sync(dd.Plan("wuwa", "3.7.2", files=(rf_small_v1, rf_pak)), dest, workers=1)
        assert res1 == {"downloaded": 2, "skipped": 0}
        assert (dest / "Wuthering Waves.exe").read_bytes() == small_v1
        assert (dest / "Client/Content/Paks/big.pak").read_bytes() == pak_data
        assert all(rng is None for _, rng in srv.requests)

        # Normal update of the small file (pak unchanged -> skipped).
        srv.requests.clear()
        files_served["/app.exe"] = small_v2
        rf_small_v2 = dd.RemoteFile(
            "Wuthering Waves.exe", f"{srv.base}/app.exe", size=len(small_v2), md5=_md5(small_v2)
        )
        res2 = dd.sync(dd.Plan("wuwa", "3.8.0", files=(rf_small_v2, rf_pak)), dest, workers=1)
        assert res2 == {"downloaded": 1, "skipped": 1}
        assert (dest / "Wuthering Waves.exe").read_bytes() == small_v2
        assert srv.requests == [("/app.exe", None)]
