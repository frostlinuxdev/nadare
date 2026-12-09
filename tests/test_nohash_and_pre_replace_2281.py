# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for #2281 items 1 and 2:
- Item 1: updates of complete installs skip re-hashing unchanged files recorded in
  ``.nadare/installed-files.json``, while Repair / Verify / interrupted / missing or
  mismatched records still hash every file.
- Item 2: CRC-64 / MD5 / SHA hashes are verified before ``os.replace`` in ``download()``,
  raising ``IntegrityError`` so the clean retry path runs without replacing existing files
  or re-reading the file a second time after promotion.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import arknights as ak
from nadare.backends import direct
from nadare.backends.winegame import WineGameBackend
from nadare.core import crc64 as crc64_mod
from nadare.core import directdl as dd
from nadare.core import download as dl
from nadare.core import installedfiles


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _crc64(data: bytes) -> int:
    return crc64_mod.crc64(data)


class _FlakyServer:
    """Local HTTP server returning a scripted sequence of byte payloads per path."""

    def __init__(self, responses: dict[str, list[bytes]]) -> None:
        self.responses = {k: list(v) for k, v in responses.items()}
        self.hits: dict[str, int] = {}
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seq = parent.responses.get(self.path)
                if not seq:
                    self.send_response(404)
                    self.end_headers()
                    return
                idx = parent.hits.get(self.path, 0)
                parent.hits[self.path] = idx + 1
                body = seq[min(idx, len(seq) - 1)]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _spy_digest_pass(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the file names passed to ``directdl._digest_pass``."""
    hashed: list[str] = []
    real = dd._digest_pass

    def wrapper(path: Path, *args: Any, **kwargs: Any) -> Any:
        hashed.append(Path(path).name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(dd, "_digest_pass", wrapper)
    return hashed


def _make_direct_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files_by_ver: dict[str, dict[str, bytes]]
) -> tuple[direct.BrownDust2Backend, dict[str, str], Server]:
    objects: dict[str, bytes] = {}
    for ver, mapping in files_by_ver.items():
        for rel, body in mapping.items():
            objects[f"/{ver}/{rel.replace(' ', '_')}"] = body
    srv = Server(objects)
    state = {"version": "1.0"}

    def plan_factory(fetch: Any = None) -> dd.Plan:
        ver = state["version"]
        rfs = tuple(
            dd.RemoteFile(
                rel,
                f"{srv.url}/{ver}/{rel.replace(' ', '_')}",
                len(body),
                md5=_md5(body),
            )
            for rel, body in files_by_ver[ver].items()
        )
        return dd.Plan("bd2", ver, files=rfs, exe="BrownDust II.exe")

    monkeypatch.setattr(direct.BrownDust2Backend, "plan_factory", staticmethod(plan_factory))
    monkeypatch.setattr(WineGameBackend, "_ensure_default_runner", lambda self, strict: None)
    monkeypatch.setattr(WineGameBackend, "_ensure_direct_prefix", lambda self: None)
    backend = direct.BrownDust2Backend(
        make_context(tmp_path, "direct-bd2", {"prefix": str(tmp_path / "pfx")})
    )
    return backend, state, srv


def _make_yostar_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files_by_ver: dict[str, dict[str, bytes]]
) -> tuple[ak.ArknightsBackend, dict[str, str], Server]:
    objects: dict[str, bytes] = {}
    for ver, mapping in files_by_ver.items():
        for rel, body in mapping.items():
            objects[f"/{ver}/{rel}"] = body
    srv = Server(objects)
    state = {"version": "1.0"}

    def make_plan(self: Any) -> dd.Plan:
        ver = state["version"]
        rfs = tuple(
            dd.RemoteFile(
                rel,
                f"{srv.url}/{ver}/{rel}",
                len(body),
                crc64=_crc64(body),
            )
            for rel, body in files_by_ver[ver].items()
        )
        return dd.Plan("arknights", ver, files=rfs, exe="Arknights.exe")

    monkeypatch.setattr(ak.ArknightsBackend, "plan", make_plan)
    monkeypatch.setattr(ak.ArknightsBackend, "manifest_source", lambda self: "https://example.test/m")
    monkeypatch.setattr(WineGameBackend, "_ensure_default_runner", lambda self, strict: None)
    monkeypatch.setattr(WineGameBackend, "_ensure_direct_prefix", lambda self: None)
    backend = ak.ArknightsBackend(
        make_context(tmp_path, ak.KIND, {"prefix": str(tmp_path / "pfx")})
    )
    return backend, state, srv


# ---------------------------------------------------------------------------
# Item 1: update of a complete install does not re-hash unchanged files
# ---------------------------------------------------------------------------
def test_update_complete_direct_install_skips_unchanged_and_hashes_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "1.0": {
            "BrownDust II.exe": b"MZ-v1",
            "unchanged.bin": b"UNCHANGED-BYTES-1234",
            "changed.bin": b"AAAA-OLD",
        },
        "2.0": {
            "BrownDust II.exe": b"MZ-v1",
            "unchanged.bin": b"UNCHANGED-BYTES-1234",
            "changed.bin": b"BBBB-NEW",  # same length so hashing is required to see the change
        },
    }
    backend, state, srv = _make_direct_game(tmp_path, monkeypatch, files)
    try:
        backend.install()
        assert installedfiles.record_path(backend.install_dir()).is_file()

        hashed = _spy_digest_pass(monkeypatch)
        state["version"] = "2.0"
        backend.update()

        assert "unchanged.bin" not in hashed
        assert "BrownDust II.exe" not in hashed
        assert "changed.bin" in hashed
        assert (backend.install_dir() / "changed.bin").read_bytes() == b"BBBB-NEW"
    finally:
        srv.close()


def test_update_complete_yostar_install_skips_unchanged_and_hashes_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "1.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
            "patched.pak": b"OLD-PAK!",
        },
        "2.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
            "patched.pak": b"NEW-PAK!",  # same length
        },
    }
    backend, state, srv = _make_yostar_game(tmp_path, monkeypatch, files)
    try:
        backend.install()
        assert installedfiles.record_path(backend.install_dir()).is_file()

        hashed = _spy_digest_pass(monkeypatch)
        state["version"] = "2.0"
        backend.update()

        assert "unchanged.pak" not in hashed
        assert "Arknights.exe" not in hashed
        assert "patched.pak" in hashed
        assert (backend.install_dir() / "patched.pak").read_bytes() == b"NEW-PAK!"
    finally:
        srv.close()


@pytest.mark.parametrize("reason", ["missing", "wrong_version", "interrupted"])
def test_update_hashes_everything_when_record_untrusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    files = {
        "1.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
        },
        "2.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
        },
    }
    backend, state, srv = _make_yostar_game(tmp_path, monkeypatch, files)
    try:
        backend.install()
        rec_path = installedfiles.record_path(backend.install_dir())
        if reason == "missing":
            rec_path.unlink()
        elif reason == "wrong_version":
            payload = json.loads(rec_path.read_text(encoding="utf-8"))
            payload["version"] = "0.9"
            rec_path.write_text(json.dumps(payload), encoding="utf-8")
        elif reason == "interrupted":
            backend._write_install_marker()

        hashed = _spy_digest_pass(monkeypatch)
        state["version"] = "2.0"
        backend.update()

        assert "unchanged.pak" in hashed
        assert "Arknights.exe" in hashed
    finally:
        srv.close()


def test_update_redownloads_file_whose_disk_size_differs_from_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "1.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
            "truncated.pak": b"FULL-LENGTH-CONTENT!",
        },
        "2.0": {
            "Arknights.exe": b"MZ-ak-1",
            "unchanged.pak": b"BIG-PAK-CONTENT-0001",
            "truncated.pak": b"FULL-LENGTH-CONTENT!",
        },
    }
    backend, state, srv = _make_yostar_game(tmp_path, monkeypatch, files)
    try:
        backend.install()
        # Truncate one file on disk so its size no longer matches the record.
        (backend.install_dir() / "truncated.pak").write_bytes(b"SHORT")

        hashed = _spy_digest_pass(monkeypatch)
        state["version"] = "2.0"
        backend.update()

        assert "unchanged.pak" not in hashed
        assert (backend.install_dir() / "truncated.pak").read_bytes() == b"FULL-LENGTH-CONTENT!"
    finally:
        srv.close()


def test_repair_and_verify_still_hash_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "1.0": {
            "Arknights.exe": b"MZ-ak-1",
            "data.pak": b"GOOD-DATA-123456",
        },
    }
    backend, _state, srv = _make_yostar_game(tmp_path, monkeypatch, files)
    try:
        backend.install()
        # Silently corrupt data.pak with the exact same byte length.
        (backend.install_dir() / "data.pak").write_bytes(b"BAD!-DATA-123456")

        hashed_verify = _spy_digest_pass(monkeypatch)
        report = backend.verify()
        assert "data.pak" in hashed_verify
        assert report["checks"]["files"] is False

        hashed_repair = _spy_digest_pass(monkeypatch)
        backend.repair()
        assert "data.pak" in hashed_repair
        assert (backend.install_dir() / "data.pak").read_bytes() == b"GOOD-DATA-123456"
    finally:
        srv.close()


def test_plan_missing_does_not_trust_size_without_matching_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"PAYLOAD-1234"
    (tmp_path / "a.bin").write_bytes(body)
    plan = dd.Plan(
        "test",
        "2.0",
        files=(dd.RemoteFile("a.bin", "https://example.invalid/a.bin", len(body), md5=_md5(body)),),
    )
    hashed = _spy_digest_pass(monkeypatch)
    # Record has matching size but no hash -> must still hash.
    missing, _ = dd.plan_missing(
        plan, tmp_path, verify=True, trusted={"a.bin": {"size": len(body)}}
    )
    assert missing == []
    assert "a.bin" in hashed


# ---------------------------------------------------------------------------
# Item 2: check hash before os.replace; IntegrityError triggers clean retry
# ---------------------------------------------------------------------------
def test_download_wrong_crc64_never_replaces_existing_and_retries_cleanly(
    tmp_path: Path,
) -> None:
    good = b"GOOD-CRC64-PAYLOAD"
    bad = b"BAD!-CRC64-PAYLOAD"
    srv = _FlakyServer({"/always-bad": [bad], "/flaky": [bad, good]})
    try:
        dest = tmp_path / "asset.pak"
        dest.write_bytes(b"EXISTING-OLD-FILE")
        with pytest.raises(dl.IntegrityError, match="crc64"):
            dl.download(
                f"{srv.url}/always-bad",
                dest,
                expected_size=len(good),
                expected_crc64=_crc64(good),
            )
        assert dest.read_bytes() == b"EXISTING-OLD-FILE"
        assert not dest.with_name(dest.name + ".part").exists()
        assert srv.hits["/always-bad"] == 2  # initial attempt + one clean retry

        result = dl.download(
            f"{srv.url}/flaky",
            dest,
            expected_size=len(good),
            expected_crc64=_crc64(good),
        )
        assert dest.read_bytes() == good
        assert result.crc64 == _crc64(good)
        assert srv.hits["/flaky"] == 2
    finally:
        srv.close()


def test_download_wrong_md5_never_replaces_existing_and_retries_cleanly(
    tmp_path: Path,
) -> None:
    good = b"GOOD-MD5-PAYLOAD!!"
    bad = b"BAD!-MD5-PAYLOAD!!"
    srv = _FlakyServer({"/always-bad": [bad], "/flaky": [bad, good]})
    try:
        dest = tmp_path / "asset.bin"
        dest.write_bytes(b"EXISTING-OLD-FILE")
        with pytest.raises(dl.IntegrityError, match="md5"):
            dl.download(
                f"{srv.url}/always-bad",
                dest,
                expected_size=len(good),
                expected_md5=_md5(good),
            )
        assert dest.read_bytes() == b"EXISTING-OLD-FILE"
        assert not dest.with_name(dest.name + ".part").exists()
        assert srv.hits["/always-bad"] == 2

        result = dl.download(
            f"{srv.url}/flaky",
            dest,
            expected_size=len(good),
            expected_md5=_md5(good),
        )
        assert dest.read_bytes() == good
        assert result.md5 == _md5(good)
        assert srv.hits["/flaky"] == 2
    finally:
        srv.close()


def test_directdl_sync_crc64_and_md5_retry_without_second_disk_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_crc = b"GOOD-YOSTAR-DATA"
    bad_crc = b"BAD!-YOSTAR-DATA"
    good_md5 = b"GOOD-DIRECT-DATA"
    bad_md5 = b"BAD!-DIRECT-DATA"
    srv = _FlakyServer(
        {
            "/yostar.pak": [bad_crc, good_crc],
            "/direct.bin": [bad_md5, good_md5],
            "/broken.pak": [bad_crc],
        }
    )
    try:
        (tmp_path / "yostar.pak").write_bytes(b"OLD-YOSTAR")
        (tmp_path / "direct.bin").write_bytes(b"OLD-DIRECT")
        hashed = _spy_digest_pass(monkeypatch)
        plan = dd.Plan(
            "test",
            "1.0",
            files=(
                dd.RemoteFile(
                    "yostar.pak",
                    f"{srv.url}/yostar.pak",
                    len(good_crc),
                    crc64=_crc64(good_crc),
                ),
                dd.RemoteFile(
                    "direct.bin",
                    f"{srv.url}/direct.bin",
                    len(good_md5),
                    md5=_md5(good_md5),
                ),
            ),
        )
        dd.sync(plan, tmp_path, workers=1)

        assert (tmp_path / "yostar.pak").read_bytes() == good_crc
        assert (tmp_path / "direct.bin").read_bytes() == good_md5
        assert srv.hits["/yostar.pak"] == 2
        assert srv.hits["/direct.bin"] == 2
        # Neither file should be re-read from disk by directdl._digest_pass after download().
        assert hashed == []

        # Permanently bad file never replaces existing or creates destination.
        bad_plan = dd.Plan(
            "test",
            "1.0",
            files=(
                dd.RemoteFile(
                    "broken.pak",
                    f"{srv.url}/broken.pak",
                    len(good_crc),
                    crc64=_crc64(good_crc),
                ),
            ),
        )
        with pytest.raises(dd.DirectError):
            dd.sync(bad_plan, tmp_path, workers=1)
        assert not (tmp_path / "broken.pak").exists()
    finally:
        srv.close()
