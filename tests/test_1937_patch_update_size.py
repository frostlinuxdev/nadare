# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A Sophon update names its size from the publisher's patch build (#1937, #1966).

getPatchBuild lists, per package, ``stats[<installed version>].compressed_size``: what the diffs
from that version weigh (HSR 4.6.0 -> 4.7.0: 5.82 GB for the game against 23.98 GB of changed
chunks). Before ldiff a Sophon update showed no size on purpose, since the build's stats weigh
the whole game. Now the update line names the diffs, but only when every package of the plan
has a diff from what is installed; otherwise some package takes the chunk path and the figure
would be too small, so there is still no line.
"""

from __future__ import annotations

import json
from pathlib import Path

from _backend_helpers import make_context
from test_1966_update_sizes import _installed, _offline
from test_sophon import hsr_fetch
from test_sophon_ldiff_1937 import FakePost, _patch_reply

from nadare.backends import direct
from nadare.core import sophon
from nadare.core.sources import hoyo

INSTALLED = "4.5.0"


def _reply(sizes: dict[str, object]) -> bytes:
    """A patch build whose packages weigh ``sizes[field]`` from INSTALLED."""
    data = json.loads(_patch_reply(tuple(sizes)))
    for entry in data["data"]["manifests"]:
        entry["stats"] = {INSTALLED: {"compressed_size": sizes[entry["matching_field"]]}}
    return json.dumps(data).encode()


def _plan(sizes: dict[str, object]):
    return hoyo.resolve("hkrpg_global", hsr_fetch(), post=FakePost(_reply(sizes)))


def _ledgers(root: Path, *names: str) -> None:
    state = root / sophon.STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    for name in names:
        (state / f"sophon-{name}.files").write_text("")


# ------------------------------------------------------------------ hoyo
def test_the_patch_source_carries_the_diffs_size_from_that_version():
    game, audio = _plan({"game": "5819944873", "en-us": "301332976"}).sophon
    assert game.patch(f"hsr-{INSTALLED}").download_bytes == 5_819_944_873
    assert audio.patch(f"hsr-{INSTALLED}-audio-en-us").download_bytes == 301_332_976


def test_a_missing_or_odd_size_is_zero():
    for odd in (None, "", "lots", "-5", True, 1.5):
        game, _ = _plan({"game": odd, "en-us": "1"}).sophon
        assert game.patch(f"hsr-{INSTALLED}").download_bytes == 0, odd


# ------------------------------------------------------------------ sophon
def test_patch_download_follows_the_installed_ledger(tmp_path):
    game, audio = _plan({"game": "500", "en-us": "30"}).sophon
    _ledgers(tmp_path, f"hsr-{INSTALLED}", f"hsr-{INSTALLED}-audio-en-us")
    assert sophon.patch_download_bytes(game, tmp_path) == 500
    assert sophon.patch_download_bytes(audio, tmp_path) == 30


def test_no_ledger_no_patch_or_a_failing_lookup_is_none(tmp_path):
    game, _ = _plan({"game": "500", "en-us": "30"}).sophon
    assert sophon.patch_download_bytes(game, tmp_path) is None  # nothing installed
    _ledgers(tmp_path, "hsr-4.1.0")  # not in diff_tags: no patch
    assert sophon.patch_download_bytes(game, tmp_path) is None

    def boom(name):
        raise RuntimeError("getPatchBuild said no")

    assert sophon.patch_download_bytes(_with_patch(game, boom), tmp_path) is None
    assert sophon.patch_download_bytes(_with_patch(game, None), tmp_path) is None


def test_a_zero_size_is_none(tmp_path):
    game, _ = _plan({"game": "0", "en-us": "30"}).sophon
    _ledgers(tmp_path, f"hsr-{INSTALLED}")
    assert sophon.patch_download_bytes(game, tmp_path) is None


def _with_patch(pkg, patch):
    import dataclasses

    return dataclasses.replace(pkg, patch=patch)


# ------------------------------------------------------------------ the page's figure
def _hsr(tmp_path):
    backend = direct.StarRailBackend(
        make_context(tmp_path, "direct-hsr", {"prefix": str(tmp_path / "pfx")})
    )
    _installed(backend, INSTALLED, "StarRail.exe")
    return backend


def _check(backend, plan, monkeypatch):
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    _offline(monkeypatch)
    return backend.status().data


def test_a_sophon_update_names_the_sum_of_its_diffs(tmp_path, monkeypatch):
    backend = _hsr(tmp_path)
    _ledgers(backend.install_dir(), f"hsr-{INSTALLED}", f"hsr-{INSTALLED}-audio-en-us")
    data = _check(backend, _plan({"game": "5000000000", "en-us": "300000000"}), monkeypatch)
    assert data["update_download_bytes"] == 5_300_000_000
    # The diffs' blobs and the staged files are checked by the sync itself; no figure here.
    assert "update_disk_bytes" not in data


def test_a_package_without_a_diff_means_no_line(tmp_path, monkeypatch):
    backend = _hsr(tmp_path)
    # The voice pack was not installed before: it downloads whole, through the chunk path.
    _ledgers(backend.install_dir(), f"hsr-{INSTALLED}")
    data = _check(backend, _plan({"game": "5000000000", "en-us": "300000000"}), monkeypatch)
    assert "update_download_bytes" not in data


def test_a_version_outside_the_diff_tags_has_no_line(tmp_path, monkeypatch):
    backend = _hsr(tmp_path)
    _ledgers(backend.install_dir(), "hsr-4.1.0", "hsr-4.1.0-audio-en-us")
    data = _check(backend, _plan({"game": "5000000000", "en-us": "300000000"}), monkeypatch)
    assert "update_download_bytes" not in data


def test_a_failed_patch_build_is_asked_once_per_plan():
    """One failing getPatchBuild must not be asked again for every package (#2260)."""
    import pytest

    from nadare.core import directdl

    calls: list[str] = []

    def post(url):
        calls.append(url)
        raise OSError("timed out")

    game, audio = hoyo.resolve("hkrpg_global", hsr_fetch(), post=post).sophon
    for pkg, name in ((game, f"hsr-{INSTALLED}"), (audio, f"hsr-{INSTALLED}-audio-en-us")):
        with pytest.raises((OSError, directdl.DirectError)):
            pkg.patch(name)
    assert len(calls) == 1


def test_voice_change_refreshes_the_sophon_estimate_even_with_a_fresh_check(tmp_path, monkeypatch):
    backend = _hsr(tmp_path)
    _ledgers(
        backend.install_dir(), f"hsr-{INSTALLED}", f"hsr-{INSTALLED}-audio-en-us",
        f"hsr-{INSTALLED}-audio-ja-jp",
    )
    _offline(monkeypatch)
    sizes = {"game": "5000000000", "en-us": "300000000", "ja-jp": "400000000"}
    backend._load_manifest = lambda: hoyo.resolve(
        "hkrpg_global", hsr_fetch(), post=FakePost(_reply(sizes)), **backend.plan_kwargs()
    )
    backend.refresh_published_version()
    assert backend.status().data["update_download_bytes"] == 5_300_000_000
    backend.ctx.profile["hoyo_voices"] = ["ja-jp"]
    assert "update_download_bytes" not in backend.status().data
    backend.refresh_published_version()
    assert backend.status().data["update_download_bytes"] == 5_400_000_000


def test_sophon_update_notice_labels_the_estimate(tmp_path, monkeypatch):
    from nadare.core import gamefacts

    backend = _hsr(tmp_path)
    _ledgers(backend.install_dir(), f"hsr-{INSTALLED}", f"hsr-{INSTALLED}-audio-en-us")
    data = _check(backend, _plan({"game": "5000000000", "en-us": "300000000"}), monkeypatch)
    assert gamefacts.update_size_line(data) == "Estimated update download is 4.9 GiB."
