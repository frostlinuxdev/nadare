# SPDX-License-Identifier: GPL-3.0-or-later
"""A manifest chunk name is one safe path segment in every download URL (audit 11-30, P04 F7).

The predownload cache checked the name, but the install path pasted it into the CDN URL as it
came: ``../`` or ``?x=`` from a hostile manifest reshaped the request.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.core import sophon


def _pkg():
    return SimpleNamespace(chunk_url="https://cdn.example/chunks", chunk_suffix="")


@pytest.mark.parametrize("name", ["../../admin", "a/b", "x?y=1", "x#frag", ".hidden", "a b", ""])
def test_a_hostile_chunk_name_never_reaches_a_url(name):
    with pytest.raises(sophon.SophonError):
        sophon.chunk_url(_pkg(), SimpleNamespace(name=name))


def test_a_real_chunk_name_still_builds_its_url():
    name = "5c7f2b1e_0a1b2c3d4e5f60718293a4b5c6d7e8f9"
    assert sophon.chunk_url(_pkg(), SimpleNamespace(name=name)) == (
        f"https://cdn.example/chunks/{name}"
    )
