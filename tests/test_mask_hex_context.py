# SPDX-License-Identifier: GPL-3.0-or-later
"""A 32-character hex value stays readable in logs only when it is labelled as a hash.

#2506 kept MD5 checksums readable, but it kept every 32-hex value: a 128-bit session token is
also 32 hex characters, and one under an unknown key (``session=``) or on its own was written
to the log and to support reports unmasked.
"""

from __future__ import annotations

import pytest

from nadare.core import events

HEX = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    "line",
    [
        f"session={HEX}",
        f"unknownkey={HEX}",
        f"consumer_key={HEX}",
        f"connected with {HEX}",
        HEX,
        f"sid: {HEX.upper()}",
    ],
)
def test_an_unlabelled_32_hex_value_is_masked(line: str) -> None:
    masked = events.mask(line)
    assert HEX not in masked and HEX.upper() not in masked


@pytest.mark.parametrize(
    "line",
    [
        f"verified pak0.ucas md5={HEX}",
        f"expected={HEX.upper()} actual={HEX}",
        f"patch_md5={HEX}",
        f"size 123, md5 {HEX}",
        f"hash mismatch: got {HEX}",
        f"checksum: {HEX}",
        f"fetching Res/0/{HEX}.4096",
    ],
)
def test_a_hash_labelled_or_file_named_32_hex_value_stays_readable(line: str) -> None:
    assert events.mask(line) == line
