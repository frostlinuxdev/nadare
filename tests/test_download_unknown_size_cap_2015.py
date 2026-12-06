# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P01 F5 (#2015): the cap for a download of unknown size fits real game archives.

When the manifest, HEAD and the ranged probe all give no size, a download was cut at 8 GiB and the
bytes deleted, although single game archives are larger than that. The cap only guards against an
endless stream; the disk itself bounds the rest.
"""

from __future__ import annotations

from nadare.core import download


def test_the_unknown_size_cap_is_above_any_single_game_archive():
    assert download.MAX_DOWNLOAD_BYTES >= 128 << 30
