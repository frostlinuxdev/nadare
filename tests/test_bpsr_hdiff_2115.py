# SPDX-License-Identifier: GPL-3.0-or-later
"""#2115: BPSR per-file HDIFF13&zlib update patches from md5list.txt cols 4-5.

Reuses :mod:`nadare.core.hpatch` (with its zlib stream reader) and
:mod:`nadare.core.lastdiff` via :class:`nadare.backends.direct_patches.ObjectPatchMixin`.
All fixtures are local (``tests/data/hdiffpatch/p-zlib.hdiff`` and
``tests/fixtures/catalog/bpsr_*.txt``); no network access is used.
"""

from __future__ import annotations

import email.message
import hashlib
import importlib.util
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
import zipfile
from pathlib import Path
from typing import Any

import pytest
from _backend_helpers import make_context

from nadare.backends import direct, direct_patches
from nadare.backends import winegame as wg
from nadare.core import directdl as dd
from nadare.core import download, hpatch, lastdiff
from nadare.core.sources import bpsrglobal

FIX = Path(__file__).parent / "fixtures" / "catalog"
PATCHES = Path(__file__).parent / "data" / "hdiffpatch"
BASE = "https://pc-download.playbpsr.com/apj_obt"
TREE = "release_4.4"
ZLIB_PATCH = (PATCHES / "p-zlib.hdiff").read_bytes()


def _inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("bpsr_hdiff_inputs_2115", PATCHES / "inputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.inputs()


_DATA = _inputs()
OLD = _DATA["old.bin"]
NEW = _DATA["new.bin"]


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _zip_prefixed(files: dict[str, bytes], *, prefix: str = "game_mini/") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(prefix, b"")
        dirs: set[str] = set()
        for rel, body in files.items():
            parts = rel.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                d = prefix + "/".join(parts[:i]) + "/"
                if d not in dirs:
                    dirs.add(d)
                    zf.writestr(d, b"")
            zf.writestr(prefix + rel, body)
    return buf.getvalue()


def _md5list_bytes(
    files: dict[str, bytes], *, patches: dict[str, tuple[str, int]] | None = None
) -> bytes:
    patch_map = patches or {}
    rows: list[str] = []
    for rel, body in files.items():
        row = f"{_md5(body)},{len(body)},{rel}"
        if rel in patch_map:
            p_md5, p_size = patch_map[rel]
            row += f",{p_md5},{p_size}"
        rows.append(row)
    return "\n".join(rows).encode("utf-8")


def _verlist_bytes(version: str, md5list_raw: bytes, chain: tuple[str, ...] = ()) -> bytes:
    chain_str = "|".join(chain) if chain else version
    return f"{version},{_md5(md5list_raw)},{chain_str},100,1".encode()


class _Fetch:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = dict(routes)

    def __call__(self, url: str, headers: Any = None) -> bytes:
        if url not in self.routes:
            raise dd.DirectError(f"HTTP 404 for {url}")
        return self.routes[url]


class _FakeTransport:
    """In-memory HTTPS handler plugged into urllib beside download._SafeRedirectHandler."""

    def __init__(self) -> None:
        self.routes: dict[str, bytes | tuple[int, str]] = {}
        self.hits: list[tuple[str, str]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = self

        def _dispatch(req: urllib.request.Request) -> Any:
            method = req.get_method()
            url = req.full_url
            transport.hits.append((method, url))
            entry = transport.routes.get(url)
            if entry is None:
                raise urllib.error.HTTPError(
                    url, 404, "Not Found", email.message.Message(), io.BytesIO(b"")
                )
            if isinstance(entry, tuple):
                code, location = entry
                hdrs = email.message.Message()
                hdrs["Location"] = location
                hdrs["Content-Length"] = "0"
                resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, url, code=code)
                resp.msg = "Found"
                return resp
            body = entry
            code = 200
            hdrs = email.message.Message()
            range_hdr = req.get_header("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                span = range_hdr.removeprefix("bytes=")
                s_str, _, e_str = span.partition("-")
                start = int(s_str)
                end = int(e_str) if e_str else len(body) - 1
                chunk = body[start : end + 1]
                code = 206
                hdrs["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
                hdrs["Content-Length"] = str(len(chunk))
                payload = b"" if method == "HEAD" else chunk
            else:
                hdrs["Content-Length"] = str(len(body))
                payload = b"" if method == "HEAD" else body
            resp = urllib.response.addinfourl(io.BytesIO(payload), hdrs, url, code=code)
            resp.msg = "OK"
            return resp

        class _FakeHTTP(urllib.request.HTTPHandler):
            def http_open(self, req: urllib.request.Request) -> Any:
                return _dispatch(req)

        class _FakeHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req: urllib.request.Request) -> Any:
                return _dispatch(req)

        def build_opener(redirect_allowed=None):
            return urllib.request.build_opener(
                download._SafeRedirectHandler(redirect_allowed),
                _FakeHTTP(),
                _FakeHTTPS(),
            )

        def pool_open(
            self,
            url,
            *,
            headers=None,
            timeout=None,
            redirects=5,
            redirect_allowed=None,
            strict_proxy=True,
        ):
            current = url
            for _ in range(redirects + 1):
                req = urllib.request.Request(current, headers=dict(headers or {}))
                resp = _dispatch(req)
                if resp.status not in (301, 302, 303, 307, 308):
                    return resp
                target = urllib.parse.urljoin(current, resp.headers["Location"])
                if redirect_allowed is not None and not redirect_allowed(target):
                    raise download.RedirectRefused(f"redirect to disallowed URL: {target}")
                current = target
            raise download.DownloadError(f"too many redirects for {url}")

        monkeypatch.setattr(download.HttpClientPool, "open", pool_open)
        monkeypatch.setattr(download, "_build_opener", build_opener)
        monkeypatch.setattr(download, "_pool_can_serve", lambda url: False)


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> _FakeTransport:
    monkeypatch.setattr(wg.vcredist, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(wg.WineGameBackend, "_ensure_default_runner", lambda self, strict: None)
    monkeypatch.setattr(wg.WineGameBackend, "_ensure_direct_prefix", lambda self: None)
    t = _FakeTransport()
    t.install(monkeypatch)
    return t


def _publish(
    transport: _FakeTransport,
    version: str,
    files: dict[str, bytes],
    *,
    chain: tuple[str, ...] = (),
    patch_blobs: dict[str, bytes] | None = None,
    patch_meta: dict[str, tuple[str, int]] | None = None,
) -> None:
    meta = dict(patch_meta or {})
    for rel, blob in (patch_blobs or {}).items():
        meta.setdefault(rel, (_md5(blob), len(blob)))
    md5list = _md5list_bytes(files, patches=meta)
    verlist = _verlist_bytes(version, md5list, chain=chain)
    transport.routes[f"{BASE}/branch.txt"] = f"{TREE}=release".encode()
    transport.routes[f"{BASE}/{TREE}/last/verlist.txt"] = verlist
    transport.routes[f"{BASE}/{TREE}/last/md5list.txt"] = md5list
    transport.routes[f"{BASE}/{TREE}/{version}/game_mini.zip"] = _zip_prefixed(files)
    for rel, body in files.items():
        quoted = urllib.parse.quote(rel, safe="/")
        transport.routes[f"{BASE}/{TREE}/{version}/game_mini/{quoted}"] = body
    for rel, blob in (patch_blobs or {}).items():
        quoted = urllib.parse.quote(rel, safe="/")
        transport.routes[f"{BASE}/{TREE}/{version}/patches/{quoted}.hdiff"] = blob


def _backend(tmp_path: Path) -> direct.BpsrBackend:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c").mkdir(parents=True, exist_ok=True)
    ctx = make_context(tmp_path, "direct-bpsr", {"prefix": str(pfx)}, "bpsr")
    return direct.BpsrBackend(ctx)


# ---- source parsing --------------------------------------------------------------------------


def test_resolve_parses_prev_version_and_hdiff_patch_entries_from_recorded_fixtures():
    routes = {
        f"{BASE}/branch.txt": f"{TREE}=release\n".encode(),
        f"{BASE}/{TREE}/last/verlist.txt": (FIX / "bpsr_verlist.txt").read_bytes(),
        f"{BASE}/{TREE}/last/md5list.txt": (FIX / "bpsr_md5list.txt").read_bytes(),
    }
    plan = bpsrglobal.resolve(_Fetch(routes))
    assert plan.extra["prev_version"] == "1.0.46356.264"
    entries = plan.extra[bpsrglobal.PATCHES_EXTRA_KEY]
    assert [e.path for e in entries] == ["BPSR.exe", "AntiCheatExpert/ACE-Setup64.exe"]
    exe_entry = entries[0]
    assert exe_entry.new_md5 == "8cdd3c3d3a876a8cb679902e3c2cf5a3"
    assert exe_entry.new_size == 808496
    assert exe_entry.patch.md5 == "0afa6963cc1e75e1858f022fa8efe8e9"
    assert exe_entry.patch.size == 175881
    assert (
        exe_entry.patch.url == f"{BASE}/{TREE}/1.0.46902.268/patches/BPSR.exe.hdiff"
    )


@pytest.mark.parametrize(
    "bad_cols",
    [
        "not-an-md5,100",
        f"{'a' * 32},0",
        f"{'a' * 32},-5",
        f"{'a' * 32},abc",
        ",100",
        f"{'a' * 32},",
    ],
)
def test_unusable_patch_columns_are_skipped_without_failing_resolve(bad_cols):
    raw = (
        f"{_md5(NEW)},{len(NEW)},BPSR.exe,{bad_cols}\n"
        f"{_md5(b'ok')},2,BPSR_Data/boot.config,{_md5(ZLIB_PATCH).upper()},{len(ZLIB_PATCH)}\n"
    ).encode()
    routes = {
        f"{BASE}/branch.txt": f"{TREE}=release".encode(),
        f"{BASE}/{TREE}/last/verlist.txt": _verlist_bytes(
            "1.0.2", raw, chain=("1.0.1", "1.0.2")
        ),
        f"{BASE}/{TREE}/last/md5list.txt": raw,
    }
    plan = bpsrglobal.resolve(_Fetch(routes))
    assert {rf.path for rf in plan.files} == {"BPSR.exe", "BPSR_Data/boot.config"}
    entries = plan.extra[bpsrglobal.PATCHES_EXTRA_KEY]
    assert [e.path for e in entries] == ["BPSR_Data/boot.config"]
    assert entries[0].patch.md5 == _md5(ZLIB_PATCH)


def test_patch_rows_quotes_spaces_and_requires_matching_previous_version():
    spaced = "BPSR_Data/Resources/unity default resources"
    raw = (
        f"{_md5(b'exe')},3,BPSR.exe\n"
        f"{_md5(NEW)},{len(NEW)},{spaced},{_md5(ZLIB_PATCH)},{len(ZLIB_PATCH)}\n"
    ).encode()
    routes = {
        f"{BASE}/branch.txt": f"{TREE}=release".encode(),
        f"{BASE}/{TREE}/last/verlist.txt": _verlist_bytes(
            "1.0.2", raw, chain=("1.0.0", "1.0.1", "1.0.2")
        ),
        f"{BASE}/{TREE}/last/md5list.txt": raw,
    }
    plan = bpsrglobal.resolve(_Fetch(routes))
    prev_md5s = {spaced: _md5(OLD)}
    rows = bpsrglobal.patch_rows(plan, prev_md5s, installed="1.0.1")
    assert len(rows) == 1
    assert isinstance(rows[0], lastdiff.Row)
    assert rows[0].old_md5 == _md5(OLD)
    assert rows[0].new_md5 == _md5(NEW)
    assert rows[0].patch.url == (
        f"{BASE}/{TREE}/1.0.2/patches/"
        "BPSR_Data/Resources/unity%20default%20resources.hdiff"
    )
    # Two hops behind: chaining is not active yet, so no rows are emitted.
    assert bpsrglobal.patch_rows(plan, prev_md5s, installed="1.0.0") == ()
    assert bpsrglobal.patch_rows(plan, {}, installed="1.0.1") == ()


# ---- hpatch HDIFF13&zlib verification --------------------------------------------------------


def test_hpatch_applies_zlib_hdiff_and_rejects_wrong_md5(tmp_path: Path):
    old_file = tmp_path / "old.bin"
    old_file.write_bytes(OLD)
    patch_file = tmp_path / "p.hdiff"
    patch_file.write_bytes(ZLIB_PATCH)
    assert ZLIB_PATCH.startswith(b"HDIFF13&zlib\x00")

    out = tmp_path / "new.bin"
    hpatch.apply(old_file, patch_file, out, new_md5=_md5(NEW))
    assert out.read_bytes() == NEW

    bad_out = tmp_path / "bad.bin"
    with pytest.raises(hpatch.HPatchError, match="md5"):
        hpatch.apply(old_file, patch_file, bad_out, new_md5="0" * 32)
    assert not bad_out.exists()


# ---- end-to-end backend update & fallbacks ---------------------------------------------------


def test_bpsr_backend_uses_object_patch_mixin():
    assert issubclass(direct.BpsrBackend, direct_patches.ObjectPatchMixin)


def test_update_applies_zlib_hdiff_patch_without_downloading_whole_file(
    transport: _FakeTransport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    v1 = {
        "BPSR.exe": OLD,
        "BPSR_Data/app.info": b"APlus\nBPSR",
    }
    _publish(transport, "1.0.1", v1, chain=("1.0.1",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()
    assert (root / "BPSR.exe").read_bytes() == OLD

    v2 = {
        "BPSR.exe": NEW,
        "BPSR_Data/app.info": b"APlus\nBPSR",
        "BPSR_Data/added.pak": b"brand-new-file",
    }
    _publish(
        transport,
        "1.0.2",
        v2,
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )

    hpatch_calls: list[str | None] = []
    real_apply = hpatch.apply

    def spy_apply(*args: Any, **kwargs: Any) -> Path:
        hpatch_calls.append(kwargs.get("new_md5"))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(hpatch, "apply", spy_apply)

    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert f"{BASE}/{TREE}/1.0.2/patches/BPSR.exe.hdiff" in fetched
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" not in fetched
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR_Data/added.pak" in fetched
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR_Data/app.info" not in fetched
    assert hpatch_calls == [_md5(NEW)]
    assert (root / "BPSR.exe").read_bytes() == NEW
    assert (root / "BPSR_Data/added.pak").read_bytes() == b"brand-new-file"
    assert b.status().version == "1.0.2"
    assert b.verify()["verified"] is True


def test_modified_local_file_skips_hdiff_and_falls_back_to_whole_file(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, "1.0.1", {"BPSR.exe": OLD}, chain=("1.0.1",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()
    # Tamper with local file (same size, wrong md5).
    (root / "BPSR.exe").write_bytes(OLD[:-1] + bytes([OLD[-1] ^ 0xFF]))

    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW},
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )
    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert not any(".hdiff" in u for u in fetched)
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched
    assert (root / "BPSR.exe").read_bytes() == NEW


def test_corrupt_or_missing_hdiff_falls_back_to_whole_file(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, "1.0.1", {"BPSR.exe": OLD}, chain=("1.0.1",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()

    # Corrupt hdiff whose own md5/size match md5list, so download succeeds and hpatch fails.
    corrupt = b"HDIFF13&zlib\x00not-a-valid-patch"
    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW},
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": corrupt},
    )
    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert f"{BASE}/{TREE}/1.0.2/patches/BPSR.exe.hdiff" in fetched
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched
    assert (root / "BPSR.exe").read_bytes() == NEW
    assert b.verify()["verified"] is True


def test_multihop_update_skips_hdiff_and_downloads_whole_file(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, "1.0.0", {"BPSR.exe": OLD}, chain=("1.0.0",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()

    # Jump from 1.0.0 directly to 1.0.2; patches are for 1.0.1 -> 1.0.2.
    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW},
        chain=("1.0.0", "1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )
    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert not any(".hdiff" in u for u in fetched)
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched
    assert (root / "BPSR.exe").read_bytes() == NEW


def test_legacy_install_without_recorded_md5s_falls_back_then_records_md5s(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, "1.0.1", {"BPSR.exe": OLD}, chain=("1.0.1",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()
    # Simulate an install made before #2115 (manifest-files.json has no "md5s").
    record_path = root / dd.STATE_DIR / "manifest-files.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("md5s", None)
    record_path.write_text(json.dumps(record), encoding="utf-8")

    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW},
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )
    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert not any(".hdiff" in u for u in fetched)
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched
    assert (root / "BPSR.exe").read_bytes() == NEW
    updated_record = json.loads(record_path.read_text(encoding="utf-8"))
    assert updated_record["md5s"] == {"BPSR.exe": _md5(NEW)}


def test_hdiff_off_host_redirect_is_refused_and_falls_back_to_whole_file(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(transport, "1.0.1", {"BPSR.exe": OLD}, chain=("1.0.1",))
    b = _backend(tmp_path)
    b.install()
    root = b.install_dir()

    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW},
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )
    patch_url = f"{BASE}/{TREE}/1.0.2/patches/BPSR.exe.hdiff"
    transport.routes[patch_url] = (302, "https://evil.example/BPSR.exe.hdiff")
    transport.routes["https://evil.example/BPSR.exe.hdiff"] = ZLIB_PATCH

    transport.hits.clear()
    b.update()
    fetched = [u for m, u in transport.hits if m == "GET"]

    assert not any("evil.example" in u for u in fetched)
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched
    assert (root / "BPSR.exe").read_bytes() == NEW


# ---- nearest neighbouring case: repair & fresh install stay whole-file/zip -------------------


def test_repair_and_fresh_install_never_use_hdiff_patches(
    transport: _FakeTransport, tmp_path: Path
):
    _publish(
        transport,
        "1.0.2",
        {"BPSR.exe": NEW, "BPSR_Data/app.info": b"APlus\nBPSR"},
        chain=("1.0.1", "1.0.2"),
        patch_blobs={"BPSR.exe": ZLIB_PATCH},
    )
    b = _backend(tmp_path)
    b.install()
    fetched_install = [u for m, u in transport.hits if m == "GET"]
    assert f"{BASE}/{TREE}/1.0.2/game_mini.zip" in fetched_install
    assert not any(".hdiff" in u for u in fetched_install)

    root = b.install_dir()
    (root / "BPSR.exe").write_bytes(OLD)  # corrupt back to old bytes
    transport.hits.clear()
    b.repair()
    fetched_repair = [u for m, u in transport.hits if m == "GET"]
    assert not any(".hdiff" in u for u in fetched_repair)
    assert f"{BASE}/{TREE}/1.0.2/game_mini/BPSR.exe" in fetched_repair
    assert (root / "BPSR.exe").read_bytes() == NEW
