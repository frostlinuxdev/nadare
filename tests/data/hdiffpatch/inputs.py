# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Rebuild the old/new inputs the reference patches in this folder were made from (#1958).

The patches were made with the reference HDiffPatch tools (hdiffz, commit 06961361, MIT):
  hdiffz [-SD] [-c-zstd|-c-zlib] old.bin new.bin p-*.hdiff
and each one was checked with the reference hpatchz before it was kept.
"""
import random


def inputs() -> dict[str, bytes]:
    r = random.Random(1958)
    old = bytearray(r.randbytes(40000))
    new = bytearray(old)
    for i in range(0, len(new), 997):  # byte tweaks: the RLE add stream
        new[i] = (new[i] + 3) & 255
    new[5000:5000] = r.randbytes(1500)  # an insert
    del new[20000:21000]  # a delete
    new[100:100] = bytes(old[30000:32000])  # a block copied from far away
    new[12000:14000] = bytes(2000)  # a zero run
    new += r.randbytes(3000) + bytes(old[:4000])  # a new tail, then old data again
    return {
        "old.bin": bytes(old),
        "new.bin": bytes(new),
        "empty.bin": b"",
        "small-old.bin": b"hello world, " * 20,
        "small-new.bin": b"hello brave new world, " * 20,
    }


def snowbreak_inputs() -> dict[str, bytes]:
    """The pak pair ``sb-plain.hdiff`` was made from (#1963).

    Seasun's own Snowbreak diffs are plain ``HDIFF13`` (an empty compressor name), so this
    one is too:
      hdiffz sb-old.pak sb-new.pak sb-plain.hdiff
    The tweaks give the reference tool the byte additions Snowbreak's diffs carry in their
    RLE/"add" stream, and the moves, inserts and deletes a pak-sized object needs.
    """
    r = random.Random(1963)
    old = bytearray(r.randbytes(96 * 1024))
    new = bytearray(old)
    for i in range(0, len(new), 613):  # byte tweaks: the RLE add stream
        new[i] = (new[i] + 7) & 255
    new[3000:3000] = r.randbytes(900)  # an insert
    del new[40000:41800]  # a delete
    new[60000:64000] = bytes(4000)  # a zero run
    new[70000:72000] = bytes(old[10000:12000])  # a block copied from far away
    new += r.randbytes(2500)
    return {"sb-old.pak": bytes(old), "sb-new.pak": bytes(new)}
