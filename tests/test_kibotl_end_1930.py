# SPDX-License-Identifier: GPL-3.0-or-later
"""KiboTL publishes no more files Nadare can apply (#1930): after the game moves past the
pinned build, the page and the refusal point at CPDD and torikushiii instead of asking the
player to wait for a KiboTL version that will not come. Other patches keep "wait"."""

from __future__ import annotations

import dataclasses

import pytest
from test_patch_game_build import NEW, OLD, built  # noqa: F401 - fixture
from test_patch_update import PATCH_ID, env  # noqa: F401 - fixture used by built

from nadare.core import backends, patchops, patchspecs


def _as_kibotl(spec):
    return dataclasses.replace(spec, id=patchspecs.KIBOTL_EN.id)


def test_kibotl_page_note_points_at_the_other_english_patches(built):  # noqa: F811 - the fixture imported above
    built["build"]["now"] = NEW
    note = patchops.page_note(built["backend"], _as_kibotl(built["spec_v1"]))
    assert "CPDD" in note and "torikushiii" in note
    assert "once a version" not in note


def test_kibotl_page_note_with_files_left_says_turn_it_off_and_the_others(built, monkeypatch):  # noqa: F811 - the fixture imported above
    spec = _as_kibotl(built["spec_v1"])
    monkeypatch.setattr(patchops, "recorded", lambda backend: {spec.id: object()})
    built["build"]["now"] = NEW
    note = patchops.page_note(built["backend"], spec)
    assert "Turn it off" in note
    assert "CPDD" in note and "torikushiii" in note


def test_kibotl_refusal_names_both_builds_and_the_other_patches():
    spec = patchspecs.KIBOTL_EN
    err = patchops._build_refusal(spec, OLD, NEW)
    assert isinstance(err, backends.BackendError)
    msg = str(err)
    assert OLD in msg and NEW in msg
    assert "CPDD" in msg and "torikushiii" in msg
    assert "wait for a version" not in msg


@pytest.mark.parametrize("patch_id", [PATCH_ID, "some-other-patch"])
def test_other_patches_still_wait_for_a_new_version(built, patch_id):  # noqa: F811 - the fixture imported above
    built["build"]["now"] = NEW
    spec = dataclasses.replace(built["spec_v1"], id=patch_id)
    assert "once a version" in patchops.page_note(built["backend"], spec)
    assert "wait for a version" in str(patchops._build_refusal(spec, OLD, NEW))
