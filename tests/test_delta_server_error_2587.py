# SPDX-License-Identifier: GPL-3.0-or-later
"""A server that is down does not cost a full download (#2587), nor what already arrived (#2591).

The whole package is the answer to a delta that does not work: gone, damaged or refused by the
decoder. A server error or a dropped connection says nothing about the delta, so the update
stops, keeps the partial file, and the next try resumes it.
"""

from __future__ import annotations

import hashlib
import http.server
import io
import os
import threading
import zipfile

import pytest

from nadare.core import directdl as dd
from nadare.core import download

SENT = 4_000_000


def _zip(name: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr(name, os.urandom(6_000_000))
    return out.getvalue()


@pytest.fixture(scope="module")
def blobs():
    return {f"/{n}.zip": _zip(f"{n}.pak") for n in ("a", "b", "full")}


@pytest.fixture
def site(blobs, monkeypatch):
    """Serves ``blobs``; ``/a.zip`` breaks off after 4 MB, then answers ``site.status``.

    A status of 0 breaks the connection again instead.
    """
    monkeypatch.setattr(download, "_sleep", lambda seconds, cancel=None: None)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            path, body = self.path, blobs[self.path]
            hits.append(path)
            bad = path == "/a.zip" and server.status is not None
            asked = self.headers.get("Range")
            start = int(asked.split("=")[1].split("-")[0]) if asked else 0
            if bad and server.status and (hits.count(path) > 1 or start >= SENT):
                self.send_response(server.status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            part = body[start:]
            self.send_response(206 if asked else 200)
            self.send_header("Content-Length", str(len(part)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"x"')
            if asked:
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.end_headers()
            if bad:
                self.wfile.write(part[: max(0, SENT - start)])
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(2)
                return
            self.wfile.write(part)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    hits: list[str] = []
    server.hits = hits
    server.status = None
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def archive(name, *, stream=False):
        data = blobs[f"/{name}.zip"]
        return dd.Archive(
            name=name,
            source=dd.RemoteFile(
                path=f"{name}.zip",
                url=f"http://127.0.0.1:{server.server_port}/{name}.zip",
                size=len(data),
                md5=hashlib.md5(data).hexdigest(),
            ),
            unwrap=("zip",),
            stream=stream,
        )

    server.archive = archive
    yield server
    server.shutdown()
    server.server_close()


def _cached(root) -> list[int]:
    return [p.stat().st_size for p in root.rglob("*") if p.is_file() and dd.DL_DIR in p.parts]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [500, 503, 429, 0])
def test_a_server_error_on_the_delta_stops_and_the_retry_resumes(
    site, blobs, tmp_path, status, stream
):
    site.status = status
    plan = dd.Plan(
        "T",
        "2",
        archives=(site.archive("a", stream=stream),),
        fallback=dd.Plan("T", "2", archives=(site.archive("full"),)),
    )
    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path, workers=1)
    assert "/full.zip" not in site.hits
    if not stream:
        assert max(_cached(tmp_path), default=0) >= SENT

    site.status = None
    dd.sync(plan, tmp_path, workers=1)
    assert (tmp_path / "a.pak").is_file()
    assert "/full.zip" not in site.hits


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_delta_the_server_will_not_give_still_falls_back(site, tmp_path, status):
    site.status = status
    plan = dd.Plan(
        "T",
        "2",
        archives=(site.archive("a"),),
        fallback=dd.Plan("T", "2", archives=(site.archive("full"),)),
    )
    dd.sync(plan, tmp_path, workers=1)
    assert (tmp_path / "full.pak").is_file()


def test_a_full_disk_on_the_delta_does_not_start_the_larger_download(site, tmp_path, monkeypatch):
    calls = []

    def full(plan, dest, **kwargs):
        calls.append(plan)
        raise dd.DirectError("cannot write") from OSError(28, "No space left on device")

    monkeypatch.setattr(dd, "_sync", full)
    plan = dd.Plan("T", "2", fallback=dd.Plan("T", "2"))
    with pytest.raises(dd.DirectError):
        dd.sync(plan, tmp_path)
    assert calls == [plan]


@pytest.mark.parametrize("status", [503, 403, 404, 0])
@pytest.mark.parametrize("packs", [("a",), ("a", "b")])
def test_a_failed_pack_keeps_its_partial_file(site, tmp_path, status, packs):
    site.status = status
    with pytest.raises(dd.DirectError):
        dd.sync(
            dd.Plan("T", "2", archives=tuple(site.archive(n) for n in packs)),
            tmp_path,
            workers=1,
        )
    partial = [p for p in tmp_path.rglob("*") if p.is_file() and p.name.startswith("a.zip")]
    assert max((p.stat().st_size for p in partial), default=0) >= SENT
