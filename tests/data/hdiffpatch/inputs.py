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
