# SPDX-License-Identifier: GPL-3.0-or-later
"""One free-space figure: what the check needs is what every keep-free text says."""

from __future__ import annotations

import pytest

from nadare.core import diskspace
from nadare.core.backends import BackendError


def test_free_needed_is_the_need_plus_the_margin():
    assert diskspace.free_needed(100 << 30) == int((100 << 30) * (1 + diskspace.DEFAULT_MARGIN))
    assert diskspace.free_needed(100, margin=0) == 100
    assert diskspace.free_needed(100, margin=-1) == 100
    assert diskspace.free_needed(0) == 0


def test_the_check_names_free_needed(monkeypatch, tmp_path):
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 1)
    with pytest.raises(BackendError) as err:
        diskspace.check_space(tmp_path, 80 << 30)
    assert f"need {diskspace.human_size(diskspace.free_needed(80 << 30))}," in err.value.message
