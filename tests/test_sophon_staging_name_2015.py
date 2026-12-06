# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P04 F8 (#2015): the ``.nadare-new`` staging suffix is reserved in a manifest.

A sync stages each changed file as ``<member>.nadare-new`` and deletes leftovers of that name
first. A manifest member that itself ended in ``.nadare-new`` was deleted by that cleanup: it was
fetched again on every sync, or the scan's open raised a plain FileNotFoundError.
"""

from __future__ import annotations

import pytest
from test_sophon import Build

from nadare.core import sophon


@pytest.mark.parametrize("name", ["a.bin.nadare-new", "dir/b.NADARE-NEW"])
def test_a_member_with_the_staging_suffix_is_refused(name):
    build = Build({"a.bin": b"A" * 10, name: b"B" * 10})
    with pytest.raises(sophon.SophonError, match="reserved"):
        sophon.parse_manifest(build.manifest_raw)


def test_a_name_that_only_contains_the_suffix_is_fine():
    build = Build({"a.nadare-new.bin": b"A" * 10})
    assert [e.path for e in sophon.parse_manifest(build.manifest_raw)] == ["a.nadare-new.bin"]
