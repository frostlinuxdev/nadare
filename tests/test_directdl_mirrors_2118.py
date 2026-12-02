# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2118: RemoteFile mirror failover and Reverse: 1999 download-bak host."""

from __future__ import annotations

import errno
import gzip
import hashlib
import http.server
import io
import json
import logging
import re
import socketserver
import threading
import urllib.parse
import zipfile
from pathlib import Path

import pytest

from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core.events import Cancel, Cancelled, Event
from nadare.core.sources import r1999

FIX = Path(__file__).parent / "fixtures/catalog/r1999_resource.json"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_file_failover_to_mirror_and_verified(tmp_path, monkeypatch, caplog):
    payload = b"verified game payload"
    main = "https://cdn1.example.test/game/a.bin"
    mirror = "https://cdn2.example.test/game/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=len(payload), md5=_md5(payload), mirrors=(mirror,))
    calls: list[tuple[str, object]] = []
    events: list[Event] = []
    guard = lambda u: True  # noqa: E731

    def fake_download(url, dest, **kwargs):
        calls.append((url, kwargs.get("redirect_allowed")))
        if url == main:
            raise dl.DownloadError("connection reset")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(payload)

    monkeypatch.setattr(dd, "download", fake_download)
    with caplog.at_level(logging.WARNING, logger="nadare.core.directdl"):
        dd.sync(
            dd.Plan("t", "1", files=(rf,), redirect_allowed=guard),
            tmp_path / "game",
            emit=events.append,
            workers=1,
        )

    assert calls == [(main, guard), (mirror, guard)]
    assert (tmp_path / "game/a.bin").read_bytes() == payload
    switch_events = [e for e in events if e.kind == "log" and "cdn2.example.test" in e.message]
    assert len(switch_events) == 1
    assert "cdn1.example.test" in switch_events[0].message
    switch_logs = [r for r in caplog.records if "cdn2.example.test" in r.getMessage()]
    assert len(switch_logs) == 1


def test_multiple_mirrors_tried_in_order(tmp_path, monkeypatch):
    payload = b"from third host"
    main = "https://cdn1.example.test/f.bin"
    m1 = "https://cdn2.example.test/f.bin"
    m2 = "https://cdn3.example.test/f.bin"
    rf = dd.RemoteFile("f.bin", main, size=len(payload), md5=_md5(payload), mirrors=(m1, m2))
    seen: list[str] = []
    events: list[Event] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        if url == main:
            err = dl.DownloadError("download failed")
            err.__cause__ = dl.HTTPStatusError("HTTP 503", status=503, url=url)
            raise err
        if url == m1:
            raise dl.HTTPStatusError("HTTP 404", status=404, url=url)
        Path(dest).write_bytes(payload)

    monkeypatch.setattr(dd, "download", fake_download)
    dd._download_remote(rf, tmp_path / "f.bin", emit=events.append, cancel=None)

    assert seen == [main, m1, m2]
    assert (tmp_path / "f.bin").read_bytes() == payload
    switch_logs = [e for e in events if e.kind == "log" and "backup host" in e.message]
    assert len(switch_logs) == 2


@pytest.mark.parametrize("status", [500, 502, 503, 408, 425, 429, 403, 404])
def test_failover_on_host_and_missing_http_statuses(tmp_path, monkeypatch, status):
    payload = b"ok"
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=len(payload), md5=_md5(payload), mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        if url == main:
            raise dl.HTTPStatusError(f"HTTP {status}", status=status, url=url)
        Path(dest).write_bytes(payload)

    monkeypatch.setattr(dd, "download", fake_download)
    dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)
    assert seen == [main, mirror]
    assert (tmp_path / "a.bin").read_bytes() == payload


@pytest.mark.parametrize("status", [400, 401, 410])
def test_no_failover_on_other_4xx(tmp_path, monkeypatch, status):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        raise dl.HTTPStatusError(f"HTTP {status}", status=status, url=url)

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError, match=f"HTTP {status}"):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)
    assert seen == [main]


def test_md5_mismatch_from_main_does_not_switch_to_mirror(tmp_path, monkeypatch):
    good = b"GOOD"
    target = tmp_path / "a.bin"
    target.write_bytes(b"OLD")
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=len(good), md5=_md5(good), mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        Path(dest).write_bytes(b"EVIL")

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError, match="hash mismatch"):
        dd._download_remote(rf, target, emit=None, cancel=None)

    assert seen == [main]
    assert target.read_bytes() == b"OLD"


def test_integrity_error_from_main_does_not_switch_to_mirror(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, sha256="0" * 64, mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        raise dl.IntegrityError("sha256 mismatch for a.bin")

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError, match="sha256 mismatch"):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)

    assert seen == [main]


def test_redirect_refused_does_not_switch_to_mirror(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        raise dl.RedirectRefused("redirect to disallowed URL")

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError, match="disallowed URL"):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)

    assert seen == [main]


def test_disk_full_does_not_switch_to_mirror(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, mirrors=(mirror,))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        err = dl.DownloadError("not enough disk space to download a.bin")
        err.__cause__ = OSError(errno.ENOSPC, "No space left on device")
        raise err

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError, match="not enough disk space"):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)

    assert seen == [main]


def test_cancel_stops_without_trying_mirrors(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, mirrors=(mirror,))
    seen: list[str] = []

    def fake_cancel(url, dest, **kwargs):
        seen.append(url)
        raise Cancelled("download cancelled")

    monkeypatch.setattr(dd, "download", fake_cancel)
    with pytest.raises(Cancelled):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=Cancel())
    assert seen == [main]

    # Even if a transport error arrives after the cancel token was tripped, do not switch host.
    seen.clear()
    events: list[Event] = []
    cancel = Cancel()

    def fake_error_after_cancel(url, dest, **kwargs):
        seen.append(url)
        cancel.cancel()
        raise dl.DownloadError("socket closed")

    monkeypatch.setattr(dd, "download", fake_error_after_cancel)
    with pytest.raises(Cancelled):
        dd._download_remote(rf, tmp_path / "a.bin", emit=events.append, cancel=cancel)
    assert seen == [main]
    assert not any("backup host" in e.message for e in events)


def test_no_mirrors_keeps_error_unchanged(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4)
    assert rf.mirrors == ()
    seen: list[str] = []
    events: list[Event] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        raise dl.DownloadError("simulated CDN failure")

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError) as exc_info:
        dd._download_remote(rf, tmp_path / "a.bin", emit=events.append, cancel=None)

    assert seen == [main]
    assert str(exc_info.value) == "download failed for a.bin: simulated CDN failure"
    assert not any("backup host" in e.message for e in events)


def test_archive_source_failover_and_canonical_done_record(tmp_path, monkeypatch):
    blob = _make_zip({"hello.txt": b"world"})
    main = "https://cdn1.example.test/pack.zip"
    mirror = "https://cdn2.example.test/pack.zip"
    source = dd.RemoteFile("pack.zip", main, size=len(blob), md5=_md5(blob), mirrors=(mirror,))
    plan = dd.Plan("t", "1", archives=(dd.Archive("pack", source),))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        if url == main:
            raise dl.DownloadError("primary timed out")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(blob)

    monkeypatch.setattr(dd, "download", fake_download)
    game = tmp_path / "game"
    res1 = dd.sync(plan, game, workers=1)
    assert res1["downloaded"] == 1
    assert seen == [main, mirror]
    assert (game / "hello.txt").read_bytes() == b"world"

    # The .done receipt records the canonical primary URL so a repeat sync skips the archive.
    seen.clear()
    res2 = dd.sync(plan, game, workers=1)
    assert res2 == {"downloaded": 0, "skipped": 1}
    assert seen == []


def test_packed_file_failover_to_mirror(tmp_path, monkeypatch):
    raw = b"unpacked content " * 10
    compressed = gzip.compress(raw)
    main = "https://cdn1.example.test/data.bin.gz"
    mirror = "https://cdn2.example.test/data.bin.gz"
    rf = dd.RemoteFile(
        "data.bin",
        main,
        size=len(raw),
        md5=_md5(raw),
        packed=dd.Packed("gzip", size=len(compressed), md5=_md5(compressed)),
        mirrors=(mirror,),
    )
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        if url == main:
            raise dl.DownloadError("primary unreachable")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(compressed)

    monkeypatch.setattr(dd, "download", fake_download)
    dd._download_remote(rf, tmp_path / "data.bin", emit=None, cancel=None)
    assert seen == [main, mirror]
    assert (tmp_path / "data.bin").read_bytes() == raw


def test_duplicate_mirror_not_tried_twice(tmp_path, monkeypatch):
    main = "https://cdn1.example.test/a.bin"
    mirror = "https://cdn2.example.test/a.bin"
    rf = dd.RemoteFile("a.bin", main, size=4, mirrors=(main, "", mirror, mirror))
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        seen.append(url)
        raise dl.DownloadError("down")

    monkeypatch.setattr(dd, "download", fake_download)
    with pytest.raises(dd.DirectError):
        dd._download_remote(rf, tmp_path / "a.bin", emit=None, cancel=None)
    assert seen == [main, mirror]


def test_mirror_switch_log_scrubs_query_secrets(tmp_path, monkeypatch, caplog):
    payload = b"ok"
    main = "https://user:pass@cdn1.example.test/a.bin?token=SECRET1"
    mirror = "https://cdn2.example.test/a.bin?sig=SECRET2"
    rf = dd.RemoteFile("a.bin", main, size=len(payload), md5=_md5(payload), mirrors=(mirror,))
    events: list[Event] = []

    def fake_download(url, dest, **kwargs):
        if url == main:
            raise dl.DownloadError("timed out")
        Path(dest).write_bytes(payload)

    monkeypatch.setattr(dd, "download", fake_download)
    with caplog.at_level(logging.WARNING, logger="nadare.core.directdl"):
        dd._download_remote(rf, tmp_path / "a.bin", emit=events.append, cancel=None)

    text = "\n".join(e.message for e in events) + "\n" + caplog.text
    assert "cdn1.example.test" in text and "cdn2.example.test" in text
    for secret in ("SECRET1", "SECRET2", "pass"):
        assert secret not in text


def test_local_http_failover_resumes_partial_and_enforces_redirect_guard(tmp_path, monkeypatch):
    """Real HTTP fixture: primary fails (503), mirror serves bytes and obeys redirect_allowed."""
    payload = b"0123456789abcdef" * 200
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            hits.append(path)
            port = self.server.server_address[1]
            if path == "/primary/a.bin":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/mirror/a.bin":
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start = int(rng.removeprefix("bytes=").split("-", 1)[0])
                    body = payload[start:]
                    self.send_response(206)
                    self.send_header(
                        "Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                    )
                else:
                    body = payload
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/mirror/bad-redirect":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port}/mirror/a.bin")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(dl, "_sleep", lambda *a, **k: None)
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        # Seed a partial file (simulating bytes received before primary dropped).
        dest = tmp_path / "game"
        dest.mkdir()
        (dest / "a.bin.part").write_bytes(payload[:64])

        rf = dd.RemoteFile(
            "a.bin",
            f"{base}/primary/a.bin",
            size=len(payload),
            md5=_md5(payload),
            mirrors=(f"{base}/mirror/a.bin",),
        )
        guard = lambda url: urllib.parse.urlparse(url).hostname == "127.0.0.1"  # noqa: E731
        dd.sync(dd.Plan("t", "1", files=(rf,), redirect_allowed=guard), dest, workers=1)
        assert (dest / "a.bin").read_bytes() == payload
        assert hits.count("/primary/a.bin") == dl.DEFAULT_RETRIES
        assert hits.count("/mirror/a.bin") == 1

        # A mirror redirecting to a disallowed host (localhost) must be refused.
        hits.clear()
        rf_bad = dd.RemoteFile(
            "b.bin",
            f"{base}/primary/a.bin",
            size=len(payload),
            md5=_md5(payload),
            mirrors=(f"{base}/mirror/bad-redirect",),
        )
        with pytest.raises(dd.DirectError, match="disallowed"):
            dd.sync(dd.Plan("t", "1", files=(rf_bad,), redirect_allowed=guard), dest, workers=1)
        assert not (dest / "b.bin").exists()
        assert "/mirror/a.bin" not in hits
    finally:
        srv.shutdown()
        srv.server_close()


# --- Reverse: 1999 mirror wiring ----------------------------------------------------------


def _r1999_post(resource_fixture: str = "r1999_resource.json"):
    version_doc = json.loads(FIX.with_name("r1999_version.json").read_bytes())
    resource_doc = json.loads(FIX.with_name(resource_fixture).read_bytes())

    def post(url, body, headers):
        return json.dumps(version_doc if url.endswith("/version") else resource_doc).encode()

    return post, resource_doc


@pytest.mark.parametrize(
    "fixture,current,key",
    [
        ("r1999_resource.json", "", "fullPackage"),
        ("r1999_diff.json", "3.9.0", "diffPackage"),
    ],
)
def test_r1999_plan_files_carry_download_bak_mirror(fixture, current, key):
    post, doc = _r1999_post(fixture)
    plan = r1999.resolve(post, current_version=current)
    urls = doc["data"][key]["packageUrls"]
    assert len(plan.archives) == len(urls)
    for archive, url in zip(plan.archives, urls, strict=True):
        expected_mirror = url.replace(
            "https://download.bluepoch.com/",
            "https://download-bak.bluepoch.com/",
            1,
        )
        assert archive.source.url == url
        assert archive.source.mirrors == (expected_mirror,)
        assert plan.redirect_allowed(expected_mirror)


def test_r1999_backup_url_from_api_mirrors_to_primary():
    post, doc = _r1999_post("r1999_diff.json")
    orig = doc["data"]["diffPackage"]["packageUrls"][0]
    bak = orig.replace("https://download.bluepoch.com/", "https://download-bak.bluepoch.com/", 1)
    doc["data"]["diffPackage"]["packageUrls"] = [bak]
    plan = r1999.resolve(post, current_version="3.9.0")
    assert plan.archives[0].source.url == bak
    assert plan.archives[0].source.mirrors == (orig,)


@pytest.mark.parametrize(
    "url,allowed",
    [
        ("https://download.bluepoch.com/en/game/3.9.1/a.7z", True),
        ("https://download-bak.bluepoch.com/en/game/3.9.1/a.7z", True),
        ("https://download-bak.bluepoch.com.evil/en/game/a.7z", False),
        ("https://download-bak.bluepoch.com.evil.test/en/game/a.7z", False),
        ("https://evil-download-bak.bluepoch.com/en/game/a.7z", False),
        ("http://download-bak.bluepoch.com/en/game/a.7z", False),
        ("https://user@download-bak.bluepoch.com/en/game/a.7z", False),
        ("https://user:pass@download-bak.bluepoch.com/en/game/a.7z", False),
        ("https://download-bak.bluepoch.com:443/en/game/a.7z", False),
        ("https://download-bak.bluepoch.com/en/game/a.7z#frag", False),
        ("https://download-bak.bluepoch.com/en/game\\a.7z", False),
        ("https://download-bak.bluepoch.com/en/game/a .7z", False),
        ("https://download.bluepoch.com.evil/en/game/a.7z", False),
        ("http://download.bluepoch.com/en/game/a.7z", False),
        ("https://user@download.bluepoch.com/en/game/a.7z", False),
    ],
)
def test_r1999_download_allowed_accepts_backup_and_rejects_lookalikes(url, allowed):
    assert r1999.download_allowed(url) is allowed


def test_r1999_sync_fails_over_to_download_bak(tmp_path, monkeypatch):
    fixture = Path(__file__).parent / "fixtures/sevenz"
    blob = (fixture / "lzma2.7z").read_bytes()
    digest = _md5(blob)
    version_doc = json.loads(FIX.with_name("r1999_version.json").read_bytes())
    resource_doc = json.loads(FIX.with_name("r1999_diff.json").read_bytes())
    pkg = resource_doc["data"]["diffPackage"]
    pkg["packageUrls"] = [
        re.sub(r"size_\d+_md5_[0-9a-f]{32}", f"size_{len(blob)}_md5_{digest}", url)
        for url in pkg["packageUrls"]
    ]
    pkg["packageSize"] = len(blob)

    def post(url, body, headers):
        return json.dumps(version_doc if url.endswith("/version") else resource_doc).encode()

    plan = r1999.resolve(post, current_version="3.9.0")
    seen: list[str] = []

    def fake_download(url, dest, **kwargs):
        assert kwargs["redirect_allowed"](url)
        seen.append(url)
        if urllib.parse.urlsplit(url).netloc == "download.bluepoch.com":
            raise dl.DownloadError("primary host unreachable")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(blob)

    monkeypatch.setattr(dd, "download", fake_download)
    result = dd.sync(plan, tmp_path / "game", workers=1)
    assert result["downloaded"] == 1
    assert len(seen) == 2
    assert seen[0].startswith("https://download.bluepoch.com/")
    assert seen[1].startswith("https://download-bak.bluepoch.com/")
    for path in (fixture / "expected").rglob("*"):
        if path.is_file():
            assert (
                tmp_path / "game" / path.relative_to(fixture / "expected")
            ).read_bytes() == path.read_bytes()
