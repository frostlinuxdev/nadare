# SPDX-License-Identifier: GPL-3.0-or-later
"""Duet Night Abyss incremental updates: HDIFF19 directory diff, dna.resolve, directdl, backend."""

from __future__ import annotations

import hashlib
import json
import zlib
from pathlib import Path

import pytest
import zstandard
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends.direct import DnaBackend
from nadare.core import directdl as dd
from nadare.core import diskspace, hdiffsf, krdiff
from nadare.core.backends import BackendError
from nadare.core.sources import dna

FIX = Path(__file__).parent / "fixtures"
PKG = (
    "https://pan01-cdn-ali-jp.dna-panstudio.com/Packages/Global/WindowsNoEditor/PC_OBT_Global_Pub/"
)


# ------------------------------------------------------------------ tiny HDiffPatch generator
def _pack_varint(value: int, tag_bits: int = 0, tag: int = 0) -> bytes:
    """Encode an unsigned varint in HDiffPatch's big-endian 7-bit format."""
    assert value >= 0
    width = 7 - tag_bits
    mask = (1 << width) - 1
    if value <= mask:
        return bytes([(tag << (8 - tag_bits)) | value])
    # Collect 7-bit groups until the remaining high bits fit in `width` bits.
    groups: list[int] = []
    cur = value
    while cur > mask:
        groups.append(cur & 0x7F)
        cur >>= 7
    first = (tag << (8 - tag_bits)) | (1 << width) | cur
    out = bytearray([first])
    for g in reversed(groups[1:]):
        out.append(0x80 | g)
    out.append(groups[0])
    return bytes(out)


def _checksum(kind: str, data: bytes) -> bytes:
    if kind == "":
        return b""
    if kind == "crc32":
        return (zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, "little")
    if kind == "adler32":
        return (zlib.adler32(data) & 0xFFFFFFFF).to_bytes(4, "little")
    if kind == "md5":
        return hashlib.md5(data).digest()  # noqa: S324
    if kind == "fadler64":  # the publisher's type: Nadare reads it but does not compute it
        return b"\0" * 8
    raise ValueError(kind)


def _make_sf20_body(
    old_stream: bytes,
    new_stream: bytes,
    covers: list[tuple[int, int, int]],
    *,
    compress: bool = True,
) -> bytes:
    """Build a minimal valid HDIFFSF20 body from explicit (old_pos, new_pos, length) covers."""
    step_covers = bytearray()
    step_rle = bytearray()
    step_data = bytearray()
    old_end = 0
    new_end = 0
    for old_pos, new_pos, length in covers:
        delta = old_pos - old_end
        if delta < 0:
            step_covers += _pack_varint(-delta, tag_bits=1, tag=1)
        else:
            step_covers += _pack_varint(delta, tag_bits=1, tag=0)
        gap = new_pos - new_end
        step_covers += _pack_varint(gap)
        step_covers += _pack_varint(length)
        step_data += new_stream[new_end:new_pos]
        if length:
            old_slice = old_stream[old_pos : old_pos + length]
            new_slice = new_stream[new_pos : new_pos + length]
            diff = bytes((n - o) & 0xFF for o, n in zip(old_slice, new_slice, strict=True))
            if any(diff):
                step_rle += _pack_varint(0) + _pack_varint(length) + diff
            else:
                step_rle += _pack_varint(length)
        old_end = old_pos + length
        new_end = new_pos + length
    if new_end < len(new_stream):
        # Trailing new data via a final 0-length cover.
        step_covers += _pack_varint(0, tag_bits=1, tag=0)
        step_covers += _pack_varint(len(new_stream) - new_end)
        step_covers += _pack_varint(0)
        step_data += new_stream[new_end:]
        cover_count = len(covers) + 1
    else:
        cover_count = len(covers)

    # Pack all covers into one step (the trailing new data follows the covers).
    # Wait: in HDIFFSF20 each cover's gap bytes are read from `stream` right after `step`,
    # so putting all covers in one step works because covers' gap bytes are read in order.
    raw = bytearray()
    raw += _pack_varint(len(step_covers))
    raw += _pack_varint(len(step_rle))
    raw += step_covers
    raw += step_rle
    raw += step_data
    raw_bytes = bytes(raw)
    step_mem = len(step_covers) + len(step_rle)
    if compress:
        comp_bytes = zstandard.ZstdCompressor().compress(raw_bytes)
        comp_name = b"zstd"
        comp_len = len(comp_bytes)
        payload = comp_bytes
    else:
        comp_name = b""
        comp_len = 0
        payload = raw_bytes
    header = (
        b"HDIFFSF20&"
        + comp_name
        + b"\x00"
        + _pack_varint(len(new_stream))
        + _pack_varint(len(old_stream))
        + _pack_varint(cover_count)
        + _pack_varint(step_mem)
        + _pack_varint(len(raw_bytes))
        + _pack_varint(comp_len)
    )
    return header + payload


def _make_hdiff13_body(
    old_stream: bytes,
    new_stream: bytes,
    covers: list[tuple[int, int, int]],
    *,
    compress: bool = True,
) -> bytes:
    """Build a minimal valid HDIFF13 body from explicit (old_pos, new_pos, length) covers."""
    cov_buf = bytearray()
    ctrl_buf = bytearray()
    code_buf = bytearray()
    data_buf = bytearray()
    old_end = 0
    new_end = 0
    for old_pos, new_pos, length in covers:
        delta = old_pos - old_end
        if delta < 0:
            cov_buf += _pack_varint(-delta, tag_bits=1, tag=1)
        else:
            cov_buf += _pack_varint(delta, tag_bits=1, tag=0)
        gap = new_pos - new_end
        cov_buf += _pack_varint(gap)
        cov_buf += _pack_varint(length)
        if gap:
            data_buf += new_stream[new_end:new_pos]
            ctrl_buf += _pack_varint(gap - 1, tag_bits=2, tag=0)  # skipped zero run
        if length:
            old_slice = old_stream[old_pos : old_pos + length]
            new_slice = new_stream[new_pos : new_pos + length]
            diff = bytes((n - o) & 0xFF for o, n in zip(old_slice, new_slice, strict=True))
            if any(diff):
                ctrl_buf += _pack_varint(length - 1, tag_bits=2, tag=3)  # literal copy run
                code_buf += diff
            else:
                ctrl_buf += _pack_varint(length - 1, tag_bits=2, tag=0)  # zero run
        old_end = old_pos + length
        new_end = new_pos + length
    if new_end < len(new_stream):
        tail = len(new_stream) - new_end
        data_buf += new_stream[new_end:]
        ctrl_buf += _pack_varint(tail - 1, tag_bits=2, tag=0)

    sections = [bytes(cov_buf), bytes(ctrl_buf), bytes(code_buf), bytes(data_buf)]
    comp_name = b"zstd" if compress else b""
    header = (
        b"HDIFF13&"
        + comp_name
        + b"\x00"
        + _pack_varint(len(new_stream))
        + _pack_varint(len(old_stream))
        + _pack_varint(len(covers))
    )
    payload = bytearray()
    for sec in sections:
        if compress and sec:
            comp = zstandard.ZstdCompressor().compress(sec)
            header += _pack_varint(len(sec)) + _pack_varint(len(comp))
            payload += comp
        else:
            header += _pack_varint(len(sec)) + _pack_varint(0)
            payload += sec
    return header + bytes(payload)


def _make_dir_diff(
    old_files: dict[str, bytes],
    new_files: dict[str, bytes],
    *,
    old_refs: list[str],
    new_refs: list[str],
    same_pairs: list[tuple[str, str]] = (),  # (new_path, old_path)
    new_dirs: list[str] = (),
    covers: list[tuple[int, int, int]],
    body_kind: str = "HDIFFSF20",
    checksum: str = "crc32",
    compress: bool = True,
    head_extra: bytes = b"",
) -> bytes:
    """Build a vanilla HDiffPatch HDIFF19 directory diff."""
    old_paths = sorted({"", *old_files.keys()})
    new_paths = sorted({"", *new_files.keys(), *[d.rstrip("/") + "/" for d in new_dirs]})
    old_index = {p: i for i, p in enumerate(old_paths)}
    new_index = {p: i for i, p in enumerate(new_paths)}

    old_ref_indices = sorted(old_index[p] for p in old_refs)
    new_ref_indices = sorted(new_index[p] for p in new_refs)
    ordered_old_refs = [old_paths[i] for i in old_ref_indices]
    ordered_new_refs = [new_paths[i] for i in new_ref_indices]

    old_stream = b"".join(old_files[p] for p in ordered_old_refs)
    new_stream = b"".join(new_files[p] for p in ordered_new_refs)

    ordered_same = sorted(same_pairs, key=lambda pair: new_index[pair[0]])
    copy_stream = b"".join(old_files[op] for _np, op in ordered_same)

    head = bytearray()
    old_utf8 = b"".join(p.encode("utf-8") + b"\x00" for p in old_paths)
    new_utf8 = b"".join(p.encode("utf-8") + b"\x00" for p in new_paths)
    head += old_utf8 + new_utf8
    prev = -1
    for i in old_ref_indices:
        head += _pack_varint(i - prev - 1)
        prev = i
    prev = -1
    for i in new_ref_indices:
        head += _pack_varint(i - prev - 1)
        prev = i
    for p in ordered_new_refs:
        head += _pack_varint(len(new_files[p]))
    bn, bo = -1, -1
    for np, op in ordered_same:
        ni, oi = new_index[np], old_index[op]
        head += _pack_varint(ni - bn - 1)
        diff = oi - (bo + 1)
        if diff < 0:
            head += _pack_varint(-diff, tag_bits=1, tag=1)
        else:
            head += _pack_varint(diff, tag_bits=1, tag=0)
        bn, bo = ni, oi
    head += head_extra

    head_raw = bytes(head)
    if compress:
        head_comp = zstandard.ZstdCompressor().compress(head_raw)
        head_comp_len = len(head_comp)
        head_payload = head_comp
        comp_name = b"zstd"
    else:
        head_comp_len = 0
        head_payload = head_raw
        comp_name = b""

    if body_kind == "HDIFFSF20":
        body = _make_sf20_body(old_stream, new_stream, covers, compress=compress)
    else:
        body = _make_hdiff13_body(old_stream, new_stream, covers, compress=compress)

    c_old = _checksum(checksum, old_stream)
    c_new = _checksum(checksum, new_stream)
    c_copy = _checksum(checksum, copy_stream)
    c_diff = _checksum(checksum, head_payload + body)
    c_len = len(c_old)

    fields = [
        len(old_paths),
        len(old_utf8),
        len(new_paths),
        len(new_utf8),
        len(old_ref_indices),
        len(old_stream),
        len(new_ref_indices),
        len(new_stream),
        len(ordered_same),
        len(copy_stream),
        0,  # newExecuteCount
        0,  # privateReservedDataSize
        0,  # privateExternDataSize
        0,  # externDataSize
        len(head_raw),
        head_comp_len,
        c_len,
    ]
    prefix = (
        b"HDIFF19&"
        + comp_name
        + b"&"
        + checksum.encode("ascii")
        + b"\x00"
        + b"\x01\x01"
        + b"".join(_pack_varint(v) for v in fields)
        + c_old
        + c_new
        + c_copy
        + c_diff
    )
    return prefix + head_payload + body


# ------------------------------------------------------------------ HDIFF19 / apply_dir tests
def test_vanilla_dir_head_parses_real_delta_fixture():
    with open(FIX / "hdiff/delta_small.hdiff", "rb") as f:
        head = krdiff.read_dir_head(f, allow_old=True, vanilla=True)
    assert head.old_size == 5
    assert head.old_ref_paths == ("EM.exe",)
    assert head.new_size == 70012
    assert head.same_file_pairs == ()
    assert head.checksum_type == "fadler64"
    assert len(head.checksum_old_ref) == 8


def _sample_patch_trees():
    old_files = {
        "EM.exe": b"MZ old stub v17002!!",
        "EM/data.pak": b"AAAA" * 10 + b"BBBB" * 50 + b"CCCC" * 10,
        "Engine/unchanged.dll": b"DLL-BYTES-1234567890",
        "Engine/moved.dll": b"MOVED-DLL-PAYLOAD",
        "obsolete.txt": b"remove me",
    }
    new_files = {
        "EM.exe": b"MZ new stub v18001!!",
        "EM/data.pak": b"XXXX" * 10 + b"BBBB" * 50 + b"YYYY" * 10,
        "Engine/unchanged.dll": b"DLL-BYTES-1234567890",
        "EM/moved.dll": b"MOVED-DLL-PAYLOAD",
        "EM/empty.txt": b"",
    }
    # Concatenated old_refs: EM.exe (20 B) + EM/data.pak (280 B) = 300 B
    # Concatenated new_refs: EM.exe (20 B) + EM/data.pak (280 B) = 300 B
    # Cover 1: copy 20 B from old[0:20] to new[0:20] with RLE add (changes old->new EM.exe)
    # Cover 2: copy 200 B from old[60:260] to new[60:260] (exact BBBB*50 copy after XXXX*10 gap)
    covers = [(0, 0, 20), (60, 60, 200)]
    return old_files, new_files, covers


def test_apply_dir_sf20_patches_old_files_and_copies_same_pairs(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch_bytes = _make_dir_diff(
        old_files,
        new_files,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        same_pairs=[
            ("Engine/unchanged.dll", "Engine/unchanged.dll"),
            ("EM/moved.dll", "Engine/moved.dll"),
        ],
        new_dirs=["emptydir"],
        covers=covers,
        body_kind="HDIFFSF20",
        checksum="crc32",
    )
    old_root = tmp_path / "old"
    out_root = tmp_path / "out"
    out_root.mkdir()
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    patch = tmp_path / "patch.hdiff"
    patch.write_bytes(patch_bytes)

    members = hdiffsf.apply_dir(patch, old_root, out_root)
    assert sorted(members) == sorted(new_files.keys())
    for rel, expected in new_files.items():
        assert (out_root / rel).read_bytes() == expected
    assert (out_root / "emptydir").is_dir()
    # Old tree must never be modified in place.
    assert (old_root / "EM.exe").read_bytes() == old_files["EM.exe"]


def test_apply_dir_hdiff13_reuses_hpatch_engine(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch_bytes = _make_dir_diff(
        old_files,
        new_files,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        same_pairs=[("Engine/unchanged.dll", "Engine/unchanged.dll")],
        covers=covers,
        body_kind="HDIFF13",
        checksum="crc32",
    )
    old_root = tmp_path / "old"
    out_root = tmp_path / "out"
    out_root.mkdir()
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    patch = tmp_path / "patch13.hdiff"
    patch.write_bytes(patch_bytes)

    hdiffsf.apply_dir(patch, old_root, out_root)
    assert (out_root / "EM.exe").read_bytes() == new_files["EM.exe"]
    assert (out_root / "EM/data.pak").read_bytes() == new_files["EM/data.pak"]
    assert (out_root / "Engine/unchanged.dll").read_bytes() == new_files["Engine/unchanged.dll"]


def test_apply_dir_refuses_wrong_old_file_size(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch = tmp_path / "patch.hdiff"
    patch.write_bytes(
        _make_dir_diff(
            old_files,
            new_files,
            old_refs=["EM.exe", "EM/data.pak"],
            new_refs=["EM.exe", "EM/data.pak"],
            new_dirs=["emptydir"],
            covers=covers,
            checksum="",
        )
    )
    old_root = tmp_path / "old"
    out_root = tmp_path / "out"
    out_root.mkdir()
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (old_root / "EM.exe").write_bytes(b"short")

    with pytest.raises(hdiffsf.HDiffError, match="size"):
        hdiffsf.apply_dir(patch, old_root, out_root)
    assert not any(out_root.iterdir())


def test_apply_dir_refuses_wrong_old_file_checksum(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch = tmp_path / "patch.hdiff"
    patch.write_bytes(
        _make_dir_diff(
            old_files,
            new_files,
            old_refs=["EM.exe", "EM/data.pak"],
            new_refs=["EM.exe", "EM/data.pak"],
            new_dirs=["emptydir"],
            covers=covers,
            checksum="crc32",
        )
    )
    old_root = tmp_path / "old"
    out_root = tmp_path / "out"
    out_root.mkdir()
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    # Same length, flipped byte -> size matches, checksum fails before any output is written!
    tampered = bytearray(old_files["EM.exe"])
    tampered[0] ^= 0xFF
    (old_root / "EM.exe").write_bytes(bytes(tampered))

    with pytest.raises(hdiffsf.HDiffError, match="old files.*checksum"):
        hdiffsf.apply_dir(patch, old_root, out_root)
    assert not any(out_root.iterdir())


def test_apply_dir_refuses_wrong_same_pair_checksum(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch = tmp_path / "patch.hdiff"
    patch.write_bytes(
        _make_dir_diff(
            old_files,
            new_files,
            old_refs=["EM.exe", "EM/data.pak"],
            new_refs=["EM.exe", "EM/data.pak"],
            same_pairs=[("Engine/unchanged.dll", "Engine/unchanged.dll")],
            covers=covers,
            checksum="crc32",
        )
    )
    old_root = tmp_path / "old"
    out_root = tmp_path / "out"
    out_root.mkdir()
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    tampered = bytearray(old_files["Engine/unchanged.dll"])
    tampered[0] ^= 0xFF
    (old_root / "Engine/unchanged.dll").write_bytes(bytes(tampered))

    with pytest.raises(hdiffsf.HDiffError, match="checksum"):
        hdiffsf.apply_dir(patch, old_root, out_root)


def test_apply_dir_refuses_head_leftovers_and_trailing_garbage(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    old_root = tmp_path / "old"
    for rel, data in old_files.items():
        p = old_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    bad_head = tmp_path / "bad_head.hdiff"
    bad_head.write_bytes(
        _make_dir_diff(
            old_files,
            new_files,
            old_refs=["EM.exe", "EM/data.pak"],
            new_refs=["EM.exe", "EM/data.pak"],
            covers=covers,
            head_extra=b"\x00",
        )
    )
    out1 = tmp_path / "out1"
    out1.mkdir()
    with pytest.raises(hdiffsf.HDiffError):
        hdiffsf.apply_dir(bad_head, old_root, out1)

    bad_tail = tmp_path / "bad_tail.hdiff"
    bad_tail.write_bytes(
        _make_dir_diff(
            old_files,
            new_files,
            old_refs=["EM.exe", "EM/data.pak"],
            new_refs=["EM.exe", "EM/data.pak"],
            covers=covers,
        )
        + b"extra"
    )
    out2 = tmp_path / "out2"
    out2.mkdir()
    with pytest.raises(hdiffsf.HDiffError):
        hdiffsf.apply_dir(bad_tail, old_root, out2)


# ------------------------------------------------------------------ sources/dna.py tests
class Fetch:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.urls: list[str] = []

    def __call__(self, url: str, headers=None) -> bytes:
        self.urls.append(url)
        if url not in self.routes:
            raise dd.DirectError(f"HTTP 404 for {url}")
        return self.routes[url]


def _inc_routes(*, include_inc: bool = True, installed: str = "17002") -> dict[str, bytes]:
    manifest = {
        "latest_version": "18001",
        "latest_version_number": "1.8",
        "min_supported_version": "16001",
    }
    full_doc = {
        "hdiff_file": {
            "name": "full_18001.hdiff",
            "md5": "a" * 32,
            "size": 27_700_000_000,
        },
        "new_size": 30_000_000_000,
    }
    routes = {
        PKG + "VersionManifest.json": json.dumps(manifest).encode(),
        PKG + "1.8/18001/full_18001/HPatchDiffMd5.json": json.dumps(full_doc).encode(),
    }
    if include_inc:
        inc_doc = {
            "hdiff_file": {
                "name": f"v{installed}_to_v18001.hdiff",
                "md5": "b" * 32,
                "size": 3_364_687_995,
            },
            "new_size": 29_673_924_987,
        }
        routes[PKG + f"1.8/18001/v{installed}_to_v18001/HPatchDiffMd5.json"] = json.dumps(
            inc_doc
        ).encode()
    return routes


def test_dna_resolve_returns_incremental_plan_when_supported():
    fetch = Fetch(_inc_routes())
    plan = dna.resolve(fetch, installed_build="17002")
    assert plan.version == "1.8 (18001)"
    (arc,) = plan.archives
    assert arc.name == "v17002_to_v18001.hdiff"
    assert arc.unwrap == ("hdiff-delta",)
    assert arc.slot == "client"
    assert arc.source.url == PKG + "1.8/18001/v17002_to_v18001/v17002_to_v18001.hdiff"
    assert arc.source.size == 3_364_687_995
    assert arc.installed_size == 29_673_924_987
    assert plan.extra["incremental"] is True
    assert plan.extra["installed_size"] == 29_673_924_987


def test_dna_resolve_404_incremental_falls_back_to_full():
    fetch = Fetch(_inc_routes(include_inc=False, installed="17001"))
    plan = dna.resolve(fetch, installed_build="17001")
    assert plan.version == "1.8 (18001)"
    (arc,) = plan.archives
    assert arc.name == "full_18001.hdiff"
    assert arc.unwrap == ("hdiff",)
    assert not plan.extra.get("incremental")


def test_dna_resolve_below_min_supported_uses_full_without_trying_incremental():
    fetch = Fetch(_inc_routes(installed="15000"))
    plan = dna.resolve(fetch, installed_build="15000")
    (arc,) = plan.archives
    assert arc.name == "full_18001.hdiff"
    assert arc.unwrap == ("hdiff",)
    assert not any("v15000_to_v18001" in u for u in fetch.urls)


@pytest.mark.parametrize("installed", [None, "", "bogus", "18001"])
def test_dna_resolve_unknown_or_current_build_uses_full(installed):
    fetch = Fetch(_inc_routes())
    plan = dna.resolve(fetch, installed_build=installed)
    (arc,) = plan.archives
    assert arc.name == "full_18001.hdiff"
    assert arc.unwrap == ("hdiff",)


@pytest.mark.parametrize("bad_min", ["", "../16001", 16001, None, "1.6"])
def test_dna_resolve_refuses_bad_min_supported_version(bad_min):
    routes = _inc_routes()
    manifest = json.loads(routes[PKG + "VersionManifest.json"])
    manifest["min_supported_version"] = bad_min
    routes[PKG + "VersionManifest.json"] = json.dumps(manifest).encode()
    with pytest.raises(dd.DirectError, match="min_supported_version"):
        dna.resolve(Fetch(routes), installed_build="17002")


def test_build_from_version():
    assert dna.build_from_version("1.7 (17002)") == "17002"
    assert dna.build_from_version("18001") == "18001"
    assert dna.build_from_version("1.7") is None
    assert dna.build_from_version("") is None
    assert dna.build_from_version(None) is None


# ------------------------------------------------------------------ directdl & backend tests
def test_directdl_applies_hdiff_delta_in_staging_and_swaps(tmp_path):
    old_files, new_files, covers = _sample_patch_trees()
    patch_bytes = _make_dir_diff(
        old_files,
        new_files,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        same_pairs=[
            ("Engine/unchanged.dll", "Engine/unchanged.dll"),
            ("EM/moved.dll", "Engine/moved.dll"),
        ],
        covers=covers,
        checksum="crc32",
    )
    dest = tmp_path / "game"
    for rel, data in old_files.items():
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    s = Server({"/delta.hdiff": patch_bytes})
    try:
        arc = dd.Archive(
            "v17002_to_v18001.hdiff",
            dd.RemoteFile(
                "v17002_to_v18001.hdiff",
                s.url + "/delta.hdiff",
                len(patch_bytes),
                md5=hashlib.md5(patch_bytes).hexdigest(),  # noqa: S324
            ),
            unwrap=("hdiff-delta",),
            slot="client",
            installed_size=sum(len(v) for v in new_files.values()),
        )
        plan = dd.Plan("dna", "1.8 (18001)", archives=(arc,), exe="EM.exe")
        assert dd.sync(plan, dest) == {"downloaded": 1, "skipped": 0}
        for rel, expected in new_files.items():
            assert (dest / rel).read_bytes() == expected
        assert not (dest / dd.DL_DIR).exists()
    finally:
        s.close()


def test_directdl_hdiff_delta_space_check_requires_new_plus_patch(tmp_path, monkeypatch):
    """Disk peak is old + new + patch; with old on disk, free space must cover new + patch."""
    old_files, new_files, covers = _sample_patch_trees()
    patch_bytes = _make_dir_diff(
        old_files,
        new_files,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        covers=covers,
        checksum="crc32",
    )
    dest = tmp_path / "game"
    dest.mkdir()
    s = Server({"/delta.hdiff": patch_bytes})
    try:
        # Claim new_size is 10 GiB while only 1 GiB is free (enough for patch, not new+patch).
        monkeypatch.setattr(diskspace, "free_bytes", lambda _p: 1 * 1024**3)
        arc = dd.Archive(
            "v17002_to_v18001.hdiff",
            dd.RemoteFile(
                "v17002_to_v18001.hdiff",
                s.url + "/delta.hdiff",
                len(patch_bytes),
                md5=hashlib.md5(patch_bytes).hexdigest(),  # noqa: S324
            ),
            unwrap=("hdiff-delta",),
            slot="client",
            installed_size=10 * 1024**3,
        )
        with pytest.raises(BackendError) as info:
            dd.sync(dd.Plan("dna", "1.8 (18001)", archives=(arc,), exe="EM.exe"), dest)
        assert info.value.code == 4
        assert not s.requests  # refused before downloading the patch
    finally:
        s.close()


def test_dna_backend_plan_kwargs_and_repair(tmp_path, monkeypatch):
    backend = DnaBackend(make_context(tmp_path, "direct-dna", {}))
    # Install dir missing -> no installed_build
    assert backend.plan_kwargs() == {}

    install = backend.install_dir()
    install.mkdir(parents=True)
    # Version file missing -> no installed_build
    assert backend.plan_kwargs() == {}

    # Version file present -> passes installed_build
    backend._write_version_file("1.7 (17002)", "dna")
    assert backend.plan_kwargs() == {"installed_build": "17002"}

    # Repair forces full plan (installed_build omitted)
    seen: list[dict] = []

    def fake_resolve(fetch=None, **kwargs):
        seen.append(dict(kwargs))
        return dd.Plan("dna", "1.7 (17002)", exe="EM.exe")

    monkeypatch.setattr(DnaBackend, "plan_factory", staticmethod(fake_resolve))
    monkeypatch.setattr(dd, "sync", lambda *a, **kw: {"downloaded": 0, "skipped": 0})
    monkeypatch.setattr(dd, "plan_missing", lambda *a, **kw: ([], []))
    backend.repair()
    assert seen and all("installed_build" not in kw for kw in seen)


def test_dna_backend_falls_back_to_full_on_patch_failure(tmp_path, monkeypatch):
    old_files, new_files, covers = _sample_patch_trees()
    delta_bytes = _make_dir_diff(
        old_files,
        new_files,
        old_refs=["EM.exe", "EM/data.pak"],
        new_refs=["EM.exe", "EM/data.pak"],
        covers=covers,
        checksum="crc32",
    )
    full_bytes = (FIX / "hdiff/full_small.hdiff").read_bytes()

    ctx = make_context(tmp_path, "direct-dna", {})
    logs: list[str] = []
    ctx.emit = lambda ev: logs.append(str(getattr(ev, "message", ev)))
    backend = DnaBackend(ctx)
    install = backend.install_dir()
    install.mkdir(parents=True)
    # Put a wrong-sized EM.exe so the incremental patch MUST fail!
    (install / "EM.exe").write_bytes(b"corrupt")
    backend._write_version_file("1.7 (17002)", "dna")

    s = Server({"/delta.hdiff": delta_bytes, "/full.hdiff": full_bytes})
    try:
        calls: list[str | None] = []

        def fake_resolve(fetch=None, *, installed_build=None):
            calls.append(installed_build)
            if installed_build == "17002":
                arc = dd.Archive(
                    "v17002_to_v18001.hdiff",
                    dd.RemoteFile(
                        "v17002_to_v18001.hdiff",
                        s.url + "/delta.hdiff",
                        len(delta_bytes),
                        md5=hashlib.md5(delta_bytes).hexdigest(),  # noqa: S324
                    ),
                    unwrap=("hdiff-delta",),
                    slot="client",
                    installed_size=sum(len(v) for v in new_files.values()),
                )
                return dd.Plan(
                    "dna",
                    "1.8 (18001)",
                    archives=(arc,),
                    exe="EM.exe",
                    extra={"incremental": True, "installed_size": arc.installed_size},
                )
            arc = dd.Archive(
                "full_18001.hdiff",
                dd.RemoteFile(
                    "full_18001.hdiff",
                    s.url + "/full.hdiff",
                    len(full_bytes),
                    md5=hashlib.md5(full_bytes).hexdigest(),  # noqa: S324
                ),
                unwrap=("hdiff",),
                slot="client",
                installed_size=70012,
            )
            return dd.Plan(
                "dna",
                "1.8 (18001)",
                archives=(arc,),
                exe="EM.exe",
                extra={"installed_size": 70012},
            )

        monkeypatch.setattr(DnaBackend, "plan_factory", staticmethod(fake_resolve))
        backend.update()
        assert calls == ["17002", None]
        assert (install / "EM.exe").read_bytes() == b"MZ fake stub"
        assert any("falling back to full download" in m.lower() for m in logs)
    finally:
        s.close()
