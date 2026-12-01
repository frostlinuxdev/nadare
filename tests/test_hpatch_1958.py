# SPDX-License-Identifier: GPL-3.0-or-later
"""#1958: standard HDiffPatch single-file patches (``HDIFF13`` and ``HDIFFSF20``).

The patches in ``tests/data/hdiffpatch`` were made with the reference ``hdiffz`` and checked
with the reference ``hpatchz``; ``inputs.py`` rebuilds the old and new bytes.
"""

from __future__ import annotations

import hashlib
import importlib.util
import time
from pathlib import Path

import pytest

from nadare.core import hpatch
from nadare.core.events import Cancel, Cancelled

FIX = Path(__file__).parent / "data" / "hdiffpatch"
NEW_MD5 = "1334936c2441d8b05fe81f48c3e3222d"
SMALL_MD5 = "6a8a1775c805b0ecb92a6f48f611bf7e"

#: patch, old input (``None`` for no old file), new input, md5 of the new file
CASES = [
    ("p-none.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-zstd.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-zlib.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-sf-none.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-sf-zstd.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-sf-zlib.hdiff", "old.bin", "new.bin", NEW_MD5),
    ("p-from-empty.hdiff", None, "new.bin", NEW_MD5),
    ("p-small.hdiff", "small-old.bin", "small-new.bin", SMALL_MD5),
]


def _inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("hpatch_inputs_1958", FIX / "inputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.inputs()


@pytest.fixture(scope="module")
def data() -> dict[str, bytes]:
    return _inputs()


def _folders(
    tmp_path: Path, old_bytes: bytes | None, patch_name: str
) -> tuple[Path | None, Path, Path]:
    """Put the old file and a copy of the patch in ``src``; return them and an empty ``dst``."""
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    old = None
    if old_bytes is not None:
        old = src / "old.bin"
        old.write_bytes(old_bytes)
    patch = src / patch_name
    patch.write_bytes((FIX / patch_name).read_bytes())
    return old, patch, dst


def _nothing_behind(dst: Path) -> None:
    assert not any(dst.iterdir())


def _read_varint(buf: bytes, at: int) -> tuple[int, int]:
    first = buf[at]
    at += 1
    value = first & 0x7F
    if first & 0x80:
        for _ in range(10):
            byte = buf[at]
            at += 1
            value = (value << 7) | (byte & 0x7F)
            if not byte & 0x80:
                return value, at
        raise AssertionError("varint too long")
    return value, at


def _varint(value: int, tag_bits: int = 0, tag: int = 0) -> bytes:
    width = 7 - tag_bits
    groups = [value & 0x7F]
    value >>= 7
    while value:
        groups.append(value & 0x7F)
        value >>= 7
    groups.reverse()
    if groups[0] >= 1 << width:
        groups.insert(0, 0)
    out = bytearray()
    for i, group in enumerate(groups):
        byte = group
        if i == 0:
            byte |= tag << (8 - tag_bits)
        if i + 1 < len(groups):
            byte |= 1 << (width if i == 0 else 7)
        out.append(byte)
    return bytes(out)


# ---- the format ------------------------------------------------------------------------------


@pytest.mark.parametrize(("patch_name", "old_name", "new_name", "digest"), CASES)
def test_every_fixture_rebuilds_its_new_file(
    tmp_path, data, patch_name, old_name, new_name, digest
):
    old, patch, dst = _folders(tmp_path, data[old_name] if old_name else None, patch_name)
    out = dst / "new.bin"
    got = hpatch.apply(old, patch, out, new_md5=digest)
    assert got == out
    assert got.read_bytes() == data[new_name]
    assert hashlib.md5(got.read_bytes()).hexdigest() == digest


def test_no_old_file_and_an_empty_old_file_are_the_same_thing(tmp_path, data):
    old, patch, dst = _folders(tmp_path, None, "p-from-empty.hdiff")
    assert hpatch.apply(old, patch, dst / "from-none.bin").read_bytes() == data["new.bin"]

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "old.bin").write_bytes(b"")
    patch2 = empty / "p.hdiff"
    patch2.write_bytes((FIX / "p-from-empty.hdiff").read_bytes())
    got = hpatch.apply(empty / "old.bin", patch2, empty / "from-empty.bin")
    assert got.read_bytes() == data["new.bin"]


def test_a_successful_run_leaves_only_the_output_behind(tmp_path, data):
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-zstd.hdiff")
    hpatch.apply(old, patch, dst / "new.bin")
    assert [p.name for p in dst.iterdir()] == ["new.bin"]


def test_every_rle_type_and_a_backwards_jump(tmp_path):
    """A small HDIFF13 made here: all four add types, a gap, and an old jump back."""
    old = bytes(range(256)) * 2
    add = bytes([5, 5, 1, 2, 3, 255, 255, 255, 255, 255])
    covered = bytes((a + b) & 0xFF for a, b in zip(old[10:20], add, strict=True))
    expected = b"new1" + covered + b"zz" + old[0:5] + b"end"  # 24 bytes

    covers = (
        _varint(10) + _varint(4) + _varint(10)  # old[10:20] after a 4-byte gap
        + _varint(20, 1, 1) + _varint(2) + _varint(5)  # old[0:5], 20 back
    )
    ctrl = (
        _varint(3, 2, 0)  # add 0, 4 bytes
        + _varint(1, 2, 2)  # add 5, 2 bytes
        + _varint(2, 2, 3)  # add the next 3 code bytes
        + _varint(4, 2, 1)  # add 255, 5 bytes
        + _varint(1, 2, 0)  # add 0, 2 bytes
        + _varint(4, 2, 0)  # add 0, 5 bytes
        + _varint(2, 2, 0)  # add 0, 3 bytes
    )
    code = bytes([5, 1, 2, 3])
    new_data = b"new1zzend"
    head = b"HDIFF13&\0" + b"".join(
        _varint(v) for v in (len(expected), len(old), 2)
    )
    head += b"".join(
        _varint(v) for v in (len(covers), 0, len(ctrl), 0, len(code), 0, len(new_data), 0)
    )

    src = tmp_path / "src"
    src.mkdir()
    (src / "old.bin").write_bytes(old)
    (src / "p.hdiff").write_bytes(head + covers + ctrl + code + new_data)
    got = hpatch.apply(
        src / "old.bin",
        src / "p.hdiff",
        tmp_path / "new.bin",
        new_md5=hashlib.md5(expected).hexdigest(),
    )
    assert got.read_bytes() == expected


def test_the_old_file_is_read_in_blocks(tmp_path, data, monkeypatch):
    """The module must not load the whole old file in one read."""
    monkeypatch.setattr(hpatch, "BLOCK", 512)
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-none.hdiff")
    reads: list[int] = []
    real_open = hpatch._open_plain

    class Watched:
        def __init__(self, handle):
            self._handle = handle

        def read(self, n):
            reads.append(n)
            return self._handle.read(n)

        def seek(self, pos, whence=0):
            return self._handle.seek(pos, whence)

        def fileno(self):
            return self._handle.fileno()

        def close(self):
            self._handle.close()

    def open_watched(path):
        if Path(path).name != "old.bin":
            return real_open(path)
        return Watched(real_open(path))

    monkeypatch.setattr(hpatch, "_open_plain", open_watched)
    hpatch.apply(old, patch, dst / "new.bin")
    assert reads
    assert max(reads) <= hpatch.BLOCK
    assert max(reads) < len(data["old.bin"])
    assert len(reads) > 1


def test_a_non_empty_old_file_with_a_new_file_patch_is_refused(tmp_path, data):
    old, patch, dst = _folders(tmp_path, b"x", "p-from-empty.hdiff")
    with pytest.raises(hpatch.HPatchError, match="not the one"):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)


# ---- refusals: HPatchError, and nothing left behind ------------------------------------------


def test_the_error_is_a_value_error():
    assert issubclass(hpatch.HPatchError, ValueError)


def test_a_wrong_md5_is_refused(tmp_path, data):
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-zstd.hdiff")
    with pytest.raises(hpatch.HPatchError, match="md5"):
        hpatch.apply(old, patch, dst / "new.bin", new_md5="0" * 32)
    _nothing_behind(dst)


@pytest.mark.parametrize(("patch_name", "cut"), [
    ("p-none.hdiff", 0),  # before the magic
    ("p-none.hdiff", 5),  # inside the magic
    ("p-none.hdiff", 12),  # inside the body header
    ("p-none.hdiff", 30),  # at the start of the covers
    ("p-none.hdiff", 400),  # inside the covers
    ("p-none.hdiff", 9000),  # inside the new data
    ("p-zstd.hdiff", 7000),  # inside the compressed new data
])
def test_a_truncated_patch_is_refused(tmp_path, data, patch_name, cut):
    old, patch, dst = _folders(tmp_path, data["old.bin"], patch_name)
    patch.write_bytes(patch.read_bytes()[:cut])
    with pytest.raises(hpatch.HPatchError):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)


def test_a_bad_magic_is_refused(tmp_path, data):
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-none.hdiff")
    raw = bytearray(patch.read_bytes())
    raw[:7] = b"HDIFF12"
    patch.write_bytes(bytes(raw))
    with pytest.raises(hpatch.HPatchError, match="HDIFF13"):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)


@pytest.mark.parametrize(("patch_name", "prefix", "skip"), [
    ("p-none.hdiff", b"HDIFF13&brotli\0", 9),
    ("p-sf-none.hdiff", b"HDIFFSF20&brotli\0", 10),
])
def test_an_unknown_compressor_is_refused(tmp_path, data, patch_name, prefix, skip):
    old, patch, dst = _folders(tmp_path, data["old.bin"], patch_name)
    patch.write_bytes(prefix + patch.read_bytes()[skip:])
    with pytest.raises(hpatch.HPatchError, match="brotli"):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)


@pytest.mark.parametrize(("old_bytes", "message"), [
    (b"", "not the one"),
    (b"x" * 100, "not the one"),
    (None, "needs an old file"),
])
def test_an_old_file_of_the_wrong_size_is_refused(tmp_path, data, old_bytes, message):
    old, patch, dst = _folders(tmp_path, old_bytes, "p-none.hdiff")
    with pytest.raises(hpatch.HPatchError, match=message):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)


def test_trailing_bytes_after_the_patch_are_refused(tmp_path, data):
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-none.hdiff")
    patch.write_bytes(patch.read_bytes() + b"x")
    with pytest.raises(hpatch.HPatchError, match="size"):
        hpatch.apply(old, patch, dst / "new.bin")
    _nothing_behind(dst)



def _with_new_size(raw: bytes, new_size: int) -> bytes:
    """Rebuild a patch with its first size field (``newDataSize``) replaced."""
    magic, rest = raw.split(b"&", 1)
    name, body = rest.split(b"\0", 1)
    _, at = _read_varint(body, 0)
    return magic + b"&" + name + b"\0" + _varint(new_size) + body[at:]


@pytest.mark.parametrize("patch_name", ["p-none.hdiff", "p-sf-zstd.hdiff"])
def test_a_header_with_an_absurd_size_fails_fast(tmp_path, data, patch_name):
    old, patch, dst = _folders(tmp_path, data["old.bin"], patch_name)
    patch.write_bytes(_with_new_size(patch.read_bytes(), 1 << 62))
    started = time.monotonic()
    with pytest.raises(hpatch.HPatchError, match="larger than allowed"):
        hpatch.apply(old, patch, dst / "new.bin")
    assert time.monotonic() - started < 2.0  # no huge allocation, no long copy
    _nothing_behind(dst)


def test_a_cancel_before_the_start_leaves_nothing(tmp_path, data):
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-none.hdiff")
    cancel = Cancel()
    cancel.cancel()
    with pytest.raises(Cancelled):
        hpatch.apply(old, patch, dst / "new.bin", cancel=cancel)
    _nothing_behind(dst)


def test_a_cancel_mid_way_removes_the_temp_file(tmp_path, data, monkeypatch):
    monkeypatch.setattr(hpatch, "BLOCK", 256)
    old, patch, dst = _folders(tmp_path, data["old.bin"], "p-none.hdiff")
    cancel = Cancel()
    real_open = hpatch._open_plain

    class Watched:
        def __init__(self, handle):
            self._handle = handle
            self._reads = 0

        def read(self, n):
            data_ = self._handle.read(n)
            self._reads += 1
            if self._reads == 2:  # let a little work happen, then stop
                cancel.cancel()
            return data_

        def seek(self, pos, whence=0):
            return self._handle.seek(pos, whence)

        def fileno(self):
            return self._handle.fileno()

        def close(self):
            self._handle.close()

    monkeypatch.setattr(
        hpatch, "_open_plain", lambda path: Watched(real_open(path))
        if Path(path).name == "old.bin" else real_open(path)
    )
    with pytest.raises(Cancelled):
        hpatch.apply(old, patch, dst / "new.bin", cancel=cancel)
    _nothing_behind(dst)


@pytest.mark.parametrize(("patch_name", "old_name", "new_name", "digest"), CASES)
def test_a_damaged_patch_fails_cleanly_or_yields_the_checked_file(
    tmp_path, data, patch_name, old_name, new_name, digest
):
    """Random damage only ever raises HPatchError; with ``new_md5`` nothing wrong is kept."""
    import random

    rng = random.Random(patch_name)
    old, patch, dst = _folders(tmp_path, data[old_name] if old_name else None, patch_name)
    clean = patch.read_bytes()
    for _ in range(40):
        blob = bytearray(clean)
        for _ in range(rng.choice([1, 2, 8])):
            at = rng.randrange(len(blob))
            if rng.random() < 0.7:
                blob[at] = rng.randrange(256)
            else:
                del blob[at : at + rng.randrange(1, 32)]
        patch.write_bytes(bytes(blob))
        out = dst / "new.bin"
        try:
            hpatch.apply(old, patch, out, new_md5=digest)
        except hpatch.HPatchError:
            assert not out.exists()
        else:
            assert out.read_bytes() == data[new_name]
            out.unlink()
        _nothing_behind(dst)
