# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Native d3dcompiler_47.dll provisioning and WINEDLLOVERRIDES for CPDD (#2131)."""

from __future__ import annotations

import hashlib
import http.server
import io
import logging
import os
import struct
import threading
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import azurpromilia
from nadare.core import download, externalops, externalpatch, gamesandbox, nativedll, paths

VUPLEX_REL = Path(
    "AzurPromiliaJP_Data/Plugins/x86_64/VuplexWebViewChromium/d3dcompiler_47.dll"
)
BUNDLE_REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


def _make_pe(
    *,
    machine: int = 0x8664,
    opt_magic: int = 0x020B,
    payload: bytes = b"fake-d3dcompiler-body",
    e_lfanew: int = 0x40,
) -> bytes:
    """Build a minimal synthetic PE file (PE32+ x86-64 by default)."""
    dos = bytearray(e_lfanew)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, e_lfanew)
    pe_sig = b"PE\x00\x00"
    # COFF header (20 bytes): Machine(H), NumberOfSections(H), TimeDateStamp(I),
    # PointerToSymbolTable(I), NumberOfSymbols(I), SizeOfOptionalHeader(H), Characteristics(H)
    coff = struct.pack("<HHIIIHH", machine, 0, 0, 0, 0, 2, 0x2000)
    opt = struct.pack("<H", opt_magic)
    return bytes(dos) + pe_sig + coff + opt + payload


def _make_zip(entries: dict[str, bytes], *, compress: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _RangeServer:
    """Local HTTP server serving one blob, optionally honouring or ignoring Range."""

    def __init__(self, blob: bytes, *, ignore_range: bool = False) -> None:
        self.blob = blob
        self.ignore_range = ignore_range
        self.requests: list[tuple[str, str | None]] = []
        self.full_body_served = False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                rng = self.headers.get("Range")
                outer.requests.append((self.path, rng))
                if outer.ignore_range or not rng:
                    outer.full_body_served = True
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(outer.blob)))
                    self.end_headers()
                    try:
                        self.wfile.write(outer.blob)
                    except OSError:
                        pass
                    return
                unit, _, span = rng.partition("=")
                start_s, _, end_s = span.partition("-")
                start = int(start_s)
                end = int(end_s) if end_s else len(outer.blob) - 1
                end = min(end, len(outer.blob) - 1)
                if unit.lower() != "bytes" or start < 0 or start > end:
                    self.send_response(416)
                    self.end_headers()
                    return
                chunk = outer.blob[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(outer.blob)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/pkg.nupkg"

    def __enter__(self) -> _RangeServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _patch_spec(
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    size: int,
    sha256: str,
    entry: str = nativedll.D3DCOMPILER_47.backup_entry,
) -> nativedll.NativeDllSpec:
    spec = nativedll.NativeDllSpec(
        name="d3dcompiler_47",
        filename="d3dcompiler_47.dll",
        preferred_relpaths=nativedll.D3DCOMPILER_47.preferred_relpaths,
        backup_url=url,
        backup_entry=entry,
        backup_size=size,
        backup_sha256=sha256,
    )
    monkeypatch.setitem(nativedll.SPECS, "d3dcompiler_47", spec)
    return spec


def _make_install(tmp_path: Path) -> Path:
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / BUNDLE_REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return root


class _RecordingBackend:
    kind = externalpatch.CPDD_EN.kind

    def __init__(self, root: Path, *, edits: bool = True) -> None:
        self.root = root
        self.edits = edits
        self.ctx = type("Ctx", (), {"cancel": None, "emit": lambda self, ev: None})()
        self.calls: list[dict] = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(
        self,
        args: list[str],
        cwd: Path,
        on_start=None,
        *,
        sandbox: bool = False,
        read_only=(),
        dll_overrides=(),
    ) -> int:
        exe = Path(args[0])
        dll = exe.parent / "d3dcompiler_47.dll"
        self.calls.append(
            {
                "args": list(args),
                "cwd": cwd,
                "sandbox": sandbox,
                "read_only": tuple(read_only),
                "dll_overrides": tuple(dll_overrides),
                "dll_present": dll.is_file(),
                "dll_bytes": dll.read_bytes() if dll.is_file() else None,
            }
        )
        if on_start is not None:
            on_start()
        if self.edits:
            (self.root / BUNDLE_REL).write_bytes(b"english")
        return 0


# ------------------------------------------------------------------ per-tool metadata


def test_native_dlls_field_is_on_cpdd_only():
    assert externalpatch.CPDD_EN.native_dlls == ("d3dcompiler_47",)
    assert externalpatch.TORIKUSHIII_EN.native_dlls == ()


# ------------------------------------------------------------------ source (a): game copy


def test_vuplex_game_copy_is_copied_next_to_exe_and_cached(tmp_path, caplog):
    install = _make_install(tmp_path)
    dll_bytes = _make_pe(payload=b"vuplex-v1")
    src = install / VUPLEX_REL
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(dll_bytes)

    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    with caplog.at_level(logging.INFO, logger=nativedll.__name__):
        placed = nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)

    assert placed == ver / "d3dcompiler_47.dll"
    assert placed.read_bytes() == dll_bytes
    shared = cache / "d3dcompiler_47" / "d3dcompiler_47.dll"
    assert shared.is_file() and shared.read_bytes() == dll_bytes
    assert any("game" in rec.message.lower() for rec in caplog.records)


def test_changed_game_copy_refreshes_target_and_unchanged_skips_rewrite(tmp_path):
    install = _make_install(tmp_path)
    src = install / VUPLEX_REL
    src.parent.mkdir(parents=True, exist_ok=True)
    first = _make_pe(payload=b"AAAA-1111")
    src.write_bytes(first)

    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    target = nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)
    assert target is not None and target.read_bytes() == first

    # Pin mtime in the past: an unchanged game copy must not rewrite the target.
    os.utime(target, (1_000_000, 1_000_000))
    nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)
    assert int(target.stat().st_mtime) == 1_000_000

    # Same size, different sha256: must refresh both version folder and shared cache.
    same_size_new = _make_pe(payload=b"BBBB-2222")
    assert len(same_size_new) == len(first)
    src.write_bytes(same_size_new)
    nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)
    assert target.read_bytes() == same_size_new
    assert (cache / "d3dcompiler_47" / "d3dcompiler_47.dll").read_bytes() == same_size_new

    # Different size: must also refresh.
    bigger = _make_pe(payload=b"CCCC-3333-longer")
    src.write_bytes(bigger)
    nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)
    assert target.read_bytes() == bigger


def test_alternate_location_found_by_bounded_search_skipping_symlinks(tmp_path):
    install = _make_install(tmp_path)
    outside = tmp_path / "outside.dll"
    outside.write_bytes(_make_pe(payload=b"outside-symlink"))
    # Symlink placed shallow in the install must be skipped (and rejected directly by PE check).
    sym = install / "d3dcompiler_47.dll"
    sym.symlink_to(outside)
    assert nativedll.is_pe64_x86_64_file(sym) is False

    alt = install / "Engine" / "Binaries" / "Win64" / "D3DCompiler_47.dll"
    alt.parent.mkdir(parents=True)
    alt_bytes = _make_pe(payload=b"alternate-x64")
    alt.write_bytes(alt_bytes)

    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    placed = nativedll.ensure_dll(nativedll.D3DCOMPILER_47, ver, install, cache)
    assert placed == ver / "d3dcompiler_47.dll"
    assert placed.read_bytes() == alt_bytes


def test_non_pe_and_32bit_files_are_rejected(tmp_path):
    install = _make_install(tmp_path)
    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    # Non-PE garbage at Vuplex path
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    vuplex.write_bytes(b"not a pe file at all" * 10)
    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47) is None

    # 32-bit x86 PE at Vuplex path
    vuplex.write_bytes(_make_pe(machine=0x014C, opt_magic=0x010B, payload=b"x86-32"))
    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47) is None

    # ARM64 PE32+ (right opt_magic 0x020B, wrong machine 0xAA64) rejected
    vuplex.write_bytes(_make_pe(machine=0xAA64, opt_magic=0x020B, payload=b"arm64-pe"))
    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47) is None

    # PE32 optional header magic even with x86-64 machine rejected
    vuplex.write_bytes(_make_pe(machine=0x8664, opt_magic=0x010B, payload=b"wrong-opt"))
    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47) is None

    # Valid 64-bit copy in alternate location is accepted even when Vuplex has 32-bit junk
    vuplex.write_bytes(_make_pe(machine=0x014C, opt_magic=0x010B, payload=b"x86-32"))
    alt = install / "Other" / "d3dcompiler_47.dll"
    alt.parent.mkdir(parents=True)
    good = _make_pe(payload=b"real-x64")
    alt.write_bytes(good)
    found = nativedll.find_in_install(install, nativedll.D3DCOMPILER_47)
    assert found == alt


# ------------------------------------------------------------------ source (b): shared cache


def test_shared_cached_copy_used_when_game_has_none_without_downloading(tmp_path, caplog):
    install = _make_install(tmp_path)
    cache = tmp_path / "cache"
    shared = cache / "d3dcompiler_47" / "d3dcompiler_47.dll"
    shared.parent.mkdir(parents=True)
    cached_bytes = _make_pe(payload=b"from-shared-cache")
    shared.write_bytes(cached_bytes)

    ver = cache / "patcher-v0.6.24"
    ver.mkdir(parents=True)

    def must_not_download(*args, **kwargs):
        raise AssertionError("backup download must not be called when cache has the DLL")

    with caplog.at_level(logging.INFO, logger=nativedll.__name__):
        placed = nativedll.ensure_dll(
            nativedll.D3DCOMPILER_47, ver, install, cache, fetch_range=must_not_download
        )

    assert placed == ver / "d3dcompiler_47.dll"
    assert placed.read_bytes() == cached_bytes
    assert any("cache" in rec.message.lower() for rec in caplog.records)


def test_prune_cache_keeps_shared_dll_copy(tmp_path):
    cache = tmp_path / "cache"
    old_ver = cache / "patcher-v0.6.20"
    new_ver = cache / "patcher-v0.6.23"
    shared = cache / "d3dcompiler_47" / "d3dcompiler_47.dll"
    for folder in (old_ver, new_ver, shared.parent):
        folder.mkdir(parents=True)
    (old_ver / "AzurPromiliaEnglish.exe").write_bytes(b"old-exe")
    (new_ver / "AzurPromiliaEnglish.exe").write_bytes(b"new-exe")
    dll_bytes = _make_pe(payload=b"shared-dll")
    shared.write_bytes(dll_bytes)

    freed = externalpatch.prune_cache(externalpatch.CPDD_EN, cache, keep="patcher-v0.6.23")
    assert freed > 0
    assert not old_ver.exists()
    assert new_ver.is_dir()
    assert shared.is_file() and shared.read_bytes() == dll_bytes

    # Even a tool whose tag_prefix could match the DLL folder name must keep it.
    prefix_tool = externalpatch.ExternalTool(
        id="prefixed",
        title="Prefixed",
        short="Prefixed",
        kind=externalpatch.CPDD_EN.kind,
        repo="example/tool",
        tag_prefix="d",
        exe_asset="tool.exe",
        sums_asset="",
        scan_paths=(),
        native_dlls=("d3dcompiler_47",),
    )
    (cache / "d1").mkdir()
    (cache / "d1" / "tool.exe").write_bytes(b"old")
    externalpatch.prune_cache(prefix_tool, cache, keep="d2")
    assert not (cache / "d1").exists()
    assert shared.is_file() and shared.read_bytes() == dll_bytes


# ------------------------------------------------------------------ source (c): Range download


def test_backup_range_download_accepts_right_hash_and_caches(tmp_path, monkeypatch, caplog):
    install = _make_install(tmp_path)
    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    dll_bytes = _make_pe(payload=b"microsoft-sdk-d3dcompiler-47" * 200)
    digest = hashlib.sha256(dll_bytes).hexdigest()
    archive = _make_zip(
        {
            "other/readme.txt": b"padding " * 1000,
            nativedll.D3DCOMPILER_47.backup_entry: dll_bytes,
            "z/tail.txt": b"more padding " * 500,
        },
        compress=zipfile.ZIP_DEFLATED,
    )

    with _RangeServer(archive) as srv:
        spec = _patch_spec(monkeypatch, url=srv.url, size=len(dll_bytes), sha256=digest)
        with caplog.at_level(logging.INFO, logger=nativedll.__name__):
            placed = nativedll.ensure_dll(spec, ver, install, cache)
        assert not srv.full_body_served
        assert len(srv.requests) >= 3
        assert all(rng is not None and rng.startswith("bytes=") for _, rng in srv.requests)

    assert placed == ver / "d3dcompiler_47.dll"
    assert placed.read_bytes() == dll_bytes
    shared = cache / "d3dcompiler_47" / "d3dcompiler_47.dll"
    assert shared.is_file() and shared.read_bytes() == dll_bytes
    assert any("download" in rec.message.lower() for rec in caplog.records)


def test_backup_range_download_rejected_and_removed_on_wrong_hash(tmp_path, monkeypatch):
    install = _make_install(tmp_path)
    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    dll_bytes = _make_pe(payload=b"tampered-bytes" * 50)
    archive = _make_zip({nativedll.D3DCOMPILER_47.backup_entry: dll_bytes})

    with _RangeServer(archive) as srv:
        spec = _patch_spec(
            monkeypatch, url=srv.url, size=len(dll_bytes), sha256="0" * 64
        )
        placed = nativedll.ensure_dll(spec, ver, install, cache)

    assert placed is None
    assert not (ver / "d3dcompiler_47.dll").exists()
    assert not (cache / "d3dcompiler_47" / "d3dcompiler_47.dll").exists()
    assert list(ver.iterdir()) == []


def test_backup_range_download_gives_up_when_range_ignored(tmp_path, monkeypatch):
    install = _make_install(tmp_path)
    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    dll_bytes = _make_pe(payload=b"valid-body" * 50)
    digest = hashlib.sha256(dll_bytes).hexdigest()
    archive = _make_zip({nativedll.D3DCOMPILER_47.backup_entry: dll_bytes})

    with _RangeServer(archive, ignore_range=True) as srv:
        with pytest.raises(download.DownloadError, match="HTTP 200"):
            download.http_range(srv.url, 0, 0)
        srv.requests.clear()
        spec = _patch_spec(monkeypatch, url=srv.url, size=len(dll_bytes), sha256=digest)
        placed = nativedll.ensure_dll(spec, ver, install, cache)
        # Must fail on the very first Range probe (never retry into a full download).
        assert len(srv.requests) == 1

    assert placed is None
    assert not (ver / "d3dcompiler_47.dll").exists()
    assert not (cache / "d3dcompiler_47" / "d3dcompiler_47.dll").exists()


def test_backup_download_not_called_when_game_copy_present(tmp_path, monkeypatch):
    install = _make_install(tmp_path)
    dll_bytes = _make_pe(payload=b"local-game-copy")
    src = install / VUPLEX_REL
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(dll_bytes)

    cache = tmp_path / "cache"
    ver = cache / "patcher-v0.6.23"
    ver.mkdir(parents=True)

    called = False

    def fail_range(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("must not download when game has copy")

    placed = nativedll.ensure_dll(
        nativedll.D3DCOMPILER_47, ver, install, cache, fetch_range=fail_range
    )
    assert not called
    assert placed == ver / "d3dcompiler_47.dll"
    assert placed.read_bytes() == dll_bytes


# ------------------------------------------------------------------ source (d): offline / none


def test_offline_with_nothing_runs_cpdd_anyway_and_hint_explains_why(tmp_path):
    install = _make_install(tmp_path)
    backend = _RecordingBackend(install)
    exe = paths.cache_dir() / "external" / "cpdd-en" / "patcher-v0.6.20" / "AzurPromiliaEnglish.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    release = externalpatch.Release(
        tag="patcher-v0.6.20", exe_url="https://github.com/a", sums_url="https://github.com/b"
    )

    record = externalops.run(
        backend,
        externalpatch.CPDD_EN.id,
        consent=True,
        fetch_release=lambda _t: release,
        fetch_exe=lambda *_a, **_k: exe,
    )
    assert record is not None
    assert len(backend.calls) == 1
    assert backend.calls[0]["dll_present"] is False
    assert backend.calls[0]["dll_overrides"] == ("d3dcompiler_47=n,b",)

    hint = nativedll.missing_dll_hint(externalpatch.CPDD_EN)
    assert "d3dcompiler_47.dll" in hint
    assert "Proton" in hint
    assert "game folder" in hint
    assert "downloaded" in hint
    assert nativedll.missing_dll_hint(externalpatch.TORIKUSHIII_EN) == ""


# ------------------------------------------------------------------ new version folder & flows


def test_new_version_folder_and_fallback_candidate_get_the_dll(tmp_path):
    install = _make_install(tmp_path)
    dll_bytes = _make_pe(payload=b"game-v1")
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    vuplex.write_bytes(dll_bytes)

    backend = _RecordingBackend(install)
    tool_cache = paths.cache_dir() / "external" / "cpdd-en"

    exe_v1 = tool_cache / "patcher-v0.6.22" / "AzurPromiliaEnglish.exe"
    exe_v1.parent.mkdir(parents=True)
    exe_v1.write_bytes(b"MZ-v1")
    rel_v1 = externalpatch.Release(
        tag="patcher-v0.6.22", exe_url="https://github.com/1", sums_url="https://github.com/s1"
    )
    externalops.run(
        backend,
        externalpatch.CPDD_EN.id,
        consent=True,
        fetch_release=lambda _t: rel_v1,
        fetch_exe=lambda *_a, **_k: exe_v1,
    )
    assert backend.calls[-1]["dll_present"] is True
    assert backend.calls[-1]["dll_bytes"] == dll_bytes

    # Even if the game copy vanishes, a new version folder gets it from the shared cache.
    vuplex.unlink()
    exe_v2 = tool_cache / "patcher-v0.6.23" / "AzurPromiliaEnglish.exe"
    exe_v2.parent.mkdir(parents=True)
    exe_v2.write_bytes(b"MZ-v2")
    rel_v2 = externalpatch.Release(
        tag="patcher-v0.6.23", exe_url="https://github.com/2", sums_url="https://github.com/s2"
    )
    externalops.run(
        backend,
        externalpatch.CPDD_EN.id,
        consent=True,
        fetch_release=lambda _t: rel_v2,
        fetch_exe=lambda *_a, **_k: exe_v2,
    )
    assert (exe_v2.parent / "d3dcompiler_47.dll").read_bytes() == dll_bytes
    assert backend.calls[-1]["dll_present"] is True

    # A fallback candidate exe run through _in_prefix also gets the DLL before launch.
    exe_fb = tool_cache / "patcher-v0.6.20" / "AzurPromiliaEnglish.exe"
    exe_fb.parent.mkdir(parents=True)
    exe_fb.write_bytes(b"MZ-fb")
    runner = externalops._in_prefix(backend, install, tool=externalpatch.CPDD_EN)
    runner([str(exe_fb)])
    assert (exe_fb.parent / "d3dcompiler_47.dll").read_bytes() == dll_bytes


# ------------------------------------------------------------------ WINEDLLOVERRIDES isolation


def test_merge_winedlloverrides_keeps_existing_and_avoids_duplicates():
    merge = nativedll.merge_winedlloverrides
    assert merge("", ("d3dcompiler_47=n,b",)) == "d3dcompiler_47=n,b"
    assert merge("mscoree,mshtml=", ("d3dcompiler_47=n,b",)) == "mscoree,mshtml=;d3dcompiler_47=n,b"
    assert merge("d3dcompiler_47=n,b", ("d3dcompiler_47=n,b",)) == "d3dcompiler_47=n,b"
    assert (
        merge("foo=n;d3dcompiler_47=n,b;bar=b", ("d3dcompiler_47=n,b",))
        == "foo=n;d3dcompiler_47=n,b;bar=b"
    )
    assert (
        merge("foo=n;D3DCompiler_47.dll=n,b", ("d3dcompiler_47=n,b",))
        == "foo=n;D3DCompiler_47.dll=n,b"
    )
    assert (
        merge("dxgi,d3dcompiler_47=n", ("d3dcompiler_47=n,b",))
        == "dxgi,d3dcompiler_47=n"
    )


def test_winedlloverrides_set_for_cpdd_not_torikushiii_and_not_game_launch(tmp_path, monkeypatch):
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)

    backend = azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))
    install = _make_install(tmp_path)
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    vuplex.write_bytes(_make_pe(payload=b"game-dll"))
    monkeypatch.setattr(backend, "install_dir", lambda: install)

    seen_envs: list[dict[str, str]] = []
    monkeypatch.setattr(
        backend,
        "_prefix_command",
        lambda args, extra_env=None, *, sandboxed=False: (
            ["umu-run", *args],
            {"WINEPREFIX": "p", "WINEDLLOVERRIDES": "mscoree,mshtml="},
        ),
    )

    def fake_stream(cmd, env, on_line=None, cancel=None, cwd=None, **kw):
        seen_envs.append(dict(env))
        return 0

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)

    # 1. CPDD gets d3dcompiler_47=n,b merged with existing overrides.
    cpdd_exe = (
        paths.cache_dir() / "external" / "cpdd-en" / "patcher-v0.6.23" / "AzurPromiliaEnglish.exe"
    )
    cpdd_exe.parent.mkdir(parents=True)
    cpdd_exe.write_bytes(b"MZ")
    cpdd_runner = externalops._in_prefix(backend, install, tool=externalpatch.CPDD_EN)
    cpdd_runner([str(cpdd_exe)])
    assert seen_envs[-1]["WINEDLLOVERRIDES"] == "mscoree,mshtml=;d3dcompiler_47=n,b"
    assert (cpdd_exe.parent / "d3dcompiler_47.dll").is_file()

    # 2. torikushiii does NOT get d3dcompiler_47=n,b and does NOT copy the DLL.
    monkeypatch.setattr(
        backend,
        "_secure_wrap",
        lambda cmd, env, **kw: (cmd, env),
    )
    tori_exe = paths.cache_dir() / "external" / "torikushiii-en" / "v1.0" / "AP-English-Patcher.exe"
    tori_exe.parent.mkdir(parents=True)
    tori_exe.write_bytes(b"MZ")
    tori_runner = externalops._timed(backend, install, externalpatch.TORIKUSHIII_EN, tori_exe)
    tori_runner([str(tori_exe), "--cli", "status"])
    assert seen_envs[-1]["WINEDLLOVERRIDES"] == "mscoree,mshtml="
    assert not (tori_exe.parent / "d3dcompiler_47.dll").exists()

    # 3. Game's own launch command (_prefix_command) never gets d3dcompiler_47=n,b.
    real_backend = azurpromilia.AzurPromiliaBackend(
        make_context(tmp_path / "g2", azurpromilia.KIND)
    )
    monkeypatch.setattr(real_backend, "resolve_runner", lambda: ("/fake/proton", "proton"))
    monkeypatch.setattr(
        "nadare.core.protoncmd.proton_argv",
        lambda args, **kw: ["umu-run", *args],
    )
    monkeypatch.setattr("nadare.core.protoncmd.play_speedups", lambda *a, **k: None)
    monkeypatch.setattr("nadare.core.protoncmd.note_prefix_upgrade", lambda *a, **k: None)
    _argv, game_env = real_backend._prefix_command([str(install / "AzurPromiliaJP.exe")])
    assert "d3dcompiler_47" not in game_env.get("WINEDLLOVERRIDES", "")


def test_flatpak_sandbox_exposes_native_dll_read_only(tmp_path, monkeypatch):
    """Flatpak paths: windowed CPDD sees DLL in cache dir; sandboxed tool exposes it RO."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    install = _make_install(tmp_path)
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    dll_bytes = _make_pe(payload=b"fp")
    vuplex.write_bytes(dll_bytes)
    runner = tmp_path / "runner"
    runner.mkdir()
    (runner / "proton").write_text("#!/bin/sh\n")
    env_dir = tmp_path / "env"
    env_dir.mkdir()

    # Windowed CPDD in Flatpak (proton_direct): exe & DLL sit together inside cache_dir().
    monkeypatch.setattr("nadare.core.sandbox.in_flatpak", lambda: True)
    monkeypatch.setattr("nadare.core.protoncmd.resolve_umu", lambda *a, **k: None)
    monkeypatch.setattr("nadare.core.protoncmd.play_speedups", lambda *a, **k: None)
    monkeypatch.setattr("nadare.core.protoncmd.note_prefix_upgrade", lambda *a, **k: None)
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)
    backend = cls(make_context(tmp_path / "fp_prof", azurpromilia.KIND))
    monkeypatch.setattr(backend, "prefix", lambda: prefix)
    monkeypatch.setattr(backend, "install_dir", lambda: install)
    monkeypatch.setattr(backend, "resolve_runner", lambda: (str(runner), "proton"))
    seen: dict = {}
    monkeypatch.setattr(
        azurpromilia,
        "stream",
        lambda cmd, env, **kw: seen.update(cmd=cmd, env=dict(env)) or 0,
    )
    cpdd_exe = (
        paths.cache_dir() / "external" / "cpdd-en" / "patcher-v0.6.23" / "AzurPromiliaEnglish.exe"
    )
    cpdd_exe.parent.mkdir(parents=True)
    cpdd_exe.write_bytes(b"MZ")
    externalops._in_prefix(backend, install, tool=externalpatch.CPDD_EN)([str(cpdd_exe)])
    cpdd_dll = cpdd_exe.parent / "d3dcompiler_47.dll"
    assert cpdd_dll.read_bytes() == dll_bytes
    assert "d3dcompiler_47=n,b" in seen["env"].get("WINEDLLOVERRIDES", "")
    assert str(cpdd_exe) in seen["cmd"]

    # Sandboxed Flatpak tool with native_dlls: wrap_flatpak exposes the DLL read-only.
    cmd, _env = gamesandbox.wrap_flatpak(
        [str(cpdd_exe)],
        seen["env"],
        prefix=prefix,
        install_dir=install,
        runner_dir=runner,
        home=home,
        read_only=(cpdd_exe, cpdd_dll),
        env_dir=env_dir,
        network=False,
    )
    assert f"--sandbox-expose-path-ro={cpdd_dll.resolve()}" in cmd


def test_clear_the_way_then_flow_gives_cpdd_dll_and_overrides(tmp_path):
    """Switching from CPDD to torikushiii (_clear_the_way / then=) provisions CPDD's DLL."""
    install = _make_install(tmp_path)
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    dll_bytes = _make_pe(payload=b"clear-the-way")
    vuplex.write_bytes(dll_bytes)

    # Pretend CPDD is currently applied.
    (install / "AzurPromiliaJP_Data/resources.assets").write_bytes(b"patched-marker")
    (install / BUNDLE_REL).write_bytes(b"patched-bundle")
    orig_marker_sha = hashlib.sha256(b"orig-marker").hexdigest()
    externalpatch.save_record(
        install,
        externalpatch.ExternalRecord(
            tool_id=externalpatch.CPDD_EN.id,
            tag="patcher-v0.6.23",
            exe_sha256="a" * 64,
            game_build="1.0.2",
            files={
                BUNDLE_REL: hashlib.sha256(b"patched-bundle").hexdigest(),
                "AzurPromiliaJP_Data/resources.assets": hashlib.sha256(
                    b"patched-marker"
                ).hexdigest(),
            },
            marker_sha256=orig_marker_sha,
        ),
    )

    class _UndoBackend(_RecordingBackend):
        def run_in_prefix(
            self,
            args,
            cwd,
            on_start=None,
            *,
            sandbox=False,
            read_only=(),
            dll_overrides=(),
        ):
            super().run_in_prefix(
                args, cwd, on_start=on_start, sandbox=sandbox,
                read_only=read_only, dll_overrides=dll_overrides,
            )
            # Simulate Restore Japanese in CPDD's window.
            (self.root / "AzurPromiliaJP_Data/resources.assets").write_bytes(b"orig-marker")
            (self.root / BUNDLE_REL).write_bytes(b"japanese")
            return 0

    backend = _UndoBackend(install, edits=False)
    exe = paths.cache_dir() / "external" / "cpdd-en" / "patcher-v0.6.23" / "AzurPromiliaEnglish.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    rel = externalpatch.Release(
        tag="patcher-v0.6.23", exe_url="https://github.com/a", sums_url="https://github.com/b"
    )

    externalops._clear_the_way(
        backend,
        externalpatch.TORIKUSHIII_EN,
        install,
        fetch_release=lambda _t: rel,
        fetch_exe=lambda *_a, **_k: exe,
    )
    assert len(backend.calls) == 1
    assert backend.calls[0]["dll_present"] is True
    assert backend.calls[0]["dll_bytes"] == dll_bytes
    assert backend.calls[0]["dll_overrides"] == ("d3dcompiler_47=n,b",)


def test_headless_tool_with_native_dlls_gets_dll_in_read_only_and_overrides(tmp_path):
    """Generic per-ExternalTool support: any headless tool declaring native_dlls gets both."""
    install = _make_install(tmp_path)
    vuplex = install / VUPLEX_REL
    vuplex.parent.mkdir(parents=True, exist_ok=True)
    dll_bytes = _make_pe(payload=b"headless-native")
    vuplex.write_bytes(dll_bytes)

    custom_tool = externalpatch.ExternalTool(
        id="custom-headless",
        title="Custom",
        short="Custom",
        kind=externalpatch.CPDD_EN.kind,
        repo="example/tool",
        tag_prefix="v",
        exe_asset="tool.exe",
        sums_asset="",
        scan_paths=(),
        headless=True,
        native_dlls=("d3dcompiler_47",),
    )
    exe = paths.cache_dir() / "external" / "custom-headless" / "v1" / "tool.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")

    backend = _RecordingBackend(install, edits=False)
    runner = externalops._timed(backend, install, custom_tool, exe)
    runner([str(exe), "--cli", "status"])

    expected_dll = exe.parent / "d3dcompiler_47.dll"
    assert len(backend.calls) == 1
    assert backend.calls[0]["sandbox"] is True
    assert backend.calls[0]["dll_present"] is True
    assert backend.calls[0]["dll_overrides"] == ("d3dcompiler_47=n,b",)
    assert expected_dll in backend.calls[0]["read_only"]
    assert nativedll.missing_for_exe(custom_tool, exe) == ()
    expected_dll.unlink()
    assert nativedll.missing_for_exe(custom_tool, exe) == ("d3dcompiler_47",)


def test_bounded_search_respects_depth_limit_and_skips_symlinked_dirs(tmp_path):
    install = _make_install(tmp_path)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "d3dcompiler_47.dll").write_bytes(_make_pe(payload=b"via-dir-symlink"))
    (install / "linked_sub").symlink_to(outside_dir, target_is_directory=True)

    # Too deep (depth 4 when max_depth=2)
    deep = install / "a" / "b" / "c" / "d" / "d3dcompiler_47.dll"
    deep.parent.mkdir(parents=True)
    deep.write_bytes(_make_pe(payload=b"too-deep"))

    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47, max_depth=2) is None
    assert nativedll.find_in_install(install, nativedll.D3DCOMPILER_47, max_depth=6) == deep

