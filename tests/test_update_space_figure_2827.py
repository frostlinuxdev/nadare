# SPDX-License-Identifier: GPL-3.0-or-later
"""#2827: the Downloads row and the "Not enough disk space" error name one figure."""

from __future__ import annotations

import re

import pytest

from nadare.core import diskspace, gamefacts
from nadare.core.backends import BackendError

GIB = 2**30


@pytest.mark.parametrize("need", [29 * GIB, 7 * GIB + 12345, 600 * 2**20])
def test_the_row_and_the_error_agree(tmp_path, monkeypatch, need):
    figures = {"update_download_bytes": 600 * 2**20, "update_disk_bytes": need}
    line = gamefacts.update_size_line(figures)
    monkeypatch.setattr(diskspace, "free_bytes", lambda _path: 0)
    with pytest.raises(BackendError) as caught:
        diskspace.check_space(tmp_path, need)
    asked = re.search(r"need ([\d.]+ \w+),", caught.value.message).group(1)
    assert f"{asked} free needed during the update" in line
