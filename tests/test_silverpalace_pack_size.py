# SPDX-License-Identifier: GPL-3.0-or-later
"""Silver Palace's size hints count the packs the game downloads at first start (#2405).

Nadare downloads the publisher's file list; the game then fetches its own resource packs
into the game folder. The free-space check must count both, even after a background check
cached the file list's own (smaller) total.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context

from nadare.backends import direct_silverpalace as dsp
from nadare.core import backends, diskspace, execmount

KIND = "direct-silverpalace"

#: The game's own first-start download on 1.0.0.0 (41 packs, English voice).
MEASURED_PACK_BYTES = 11_235_216_182


@pytest.fixture
def backend(tmp_path):
    values = {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game")}
    b = backends.get(KIND)(make_context(tmp_path, KIND, values))
    b.install_dir().mkdir(parents=True)
    return b


def test_the_pack_total_is_at_least_what_was_measured():
    assert dsp.GAME_PACK_BYTES >= MEASURED_PACK_BYTES


def test_the_install_size_counts_the_files_and_the_packs():
    cls = backends.get(KIND)
    assert cls.install_size_hint == dsp.INSTALLED_BYTES + dsp.GAME_PACK_BYTES
    # Nadare itself still downloads only the file list.
    assert cls.download_size_hint == dsp.INSTALLED_BYTES


def test_the_space_check_counts_the_packs_after_a_background_check(backend, monkeypatch):
    # A cached plan total (the file list alone) must not drop the packs from the check.
    monkeypatch.setattr(
        type(backend),
        "published_install_sizes",
        lambda self: (dsp.INSTALLED_BYTES, dsp.INSTALLED_BYTES),
    )
    asked = []
    monkeypatch.setattr(
        diskspace, "check_space", lambda path, needed, margin=0: asked.append(needed)
    )
    monkeypatch.setattr(diskspace.storage, "guard_install", lambda b: None)
    monkeypatch.setattr(execmount, "guard_install", lambda b: None)
    diskspace.install_space(backend)
    assert asked and asked[0] >= dsp.INSTALLED_BYTES + MEASURED_PACK_BYTES


def test_the_notice_says_the_game_downloads_more_at_first_start():
    text = str(backends.get(KIND).page_notice[0])
    assert diskspace.human_size(dsp.GAME_PACK_BYTES) in text
    assert "first start" in text
