# SPDX-License-Identifier: GPL-3.0-or-later
"""The Haoplay build's size: the full data set, not the small client only."""

from __future__ import annotations

from _backend_helpers import make_context

from nadare.backends import direct

GB = 10**9


def _backend(tmp_path):
    return direct.Gfl2HaoplayBackend(
        make_context(tmp_path, "direct-gfl2-haoplay", {"prefix": str(tmp_path / "p")})
    )


def test_the_size_hint_is_the_full_data_set(tmp_path):
    assert _backend(tmp_path).install_size_hint == int(94.0 * GB)
