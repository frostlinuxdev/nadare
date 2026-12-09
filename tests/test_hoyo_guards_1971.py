# SPDX-License-Identifier: GPL-3.0-or-later
"""#1971: HoYo Sophon guards against a silent format change, and one branch read per plan.

- ``chunk_download.url_suffix`` is forwarded to every chunk URL (empty today).
- A manifest or chunk stream compressed with anything but zstd (``compression`` 1) is refused.
- A predownload reads the branch list once, not twice.
- The frozen ``getGamePackages`` path is gone: every HoYo title resolves through Sophon.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_catalog_sources import FakeFetch, fx

from nadare.core import directdl as dd
from nadare.core import sophon
from nadare.core.sources import hoyo

BRANCHES = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches"
    "?launcher_id=VYTpXlbWo8&game_ids%5B%5D=5TIVvvcwtM"
)
BUILD = (
    "https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
    "?branch={branch}&package_id=19XDCbNucU&password=FakePass0001"
)


def _build(**changes) -> bytes:
    """The Hi3 build reply with ``changes`` applied to every manifest's download blocks."""
    data = json.loads(fx("hoyo_getBuild_hi3.json"))
    for entry in data["data"]["manifests"]:
        for block, values in changes.items():
            entry[block].update(values)
    return json.dumps(data).encode()


def _resolve(build: bytes):
    return hoyo.resolve(
        "bh3_global",
        FakeFetch(
            {BRANCHES: fx("hoyo_getGameBranches_hi3.json"), BUILD.format(branch="main"): build}
        ),
    )


def test_the_chunk_suffix_reaches_every_chunk_url():
    plan = _resolve(_build(chunk_download={"url_suffix": "?sig=abc"}))

    pkg = plan.sophon[0]
    assert pkg.chunk_suffix == "?sig=abc"
    chunk = SimpleNamespace(name="0123abcd")
    assert sophon.chunk_url(pkg, chunk) == f"{pkg.chunk_url}/0123abcd?sig=abc"


def test_no_suffix_keeps_todays_urls():
    pkg = _resolve(fx("hoyo_getBuild_hi3.json")).sophon[0]

    assert pkg.chunk_suffix == ""
    assert sophon.chunk_url(pkg, SimpleNamespace(name="ff")) == f"{pkg.chunk_url}/ff"


@pytest.mark.parametrize("block", ["manifest_download", "chunk_download"])
@pytest.mark.parametrize("compression", [0, 2, "1", None])
def test_a_stream_not_in_zstd_is_refused(block, compression):
    with pytest.raises(dd.DirectError, match="compress"):
        _resolve(_build(**{block: {"compression": compression}}))


def test_a_suffix_that_is_not_text_is_refused():
    with pytest.raises(dd.DirectError):
        _resolve(_build(chunk_download={"url_suffix": 5}))


def test_a_predownload_reads_the_branch_list_once():
    branches = json.loads(fx("hoyo_getGameBranches_hi3.json"))
    first = branches["data"]["game_branches"][0]
    pre = dict(first["main"], tag="9.2.0", branch="predownload")
    first["pre_download"] = pre
    fetch = FakeFetch(
        {
            BRANCHES: json.dumps(branches).encode(),
            BUILD.format(branch="predownload"): fx("hoyo_getBuild_hi3.json"),
        }
    )

    plan = hoyo.resolve_predownload("bh3_global", fetch)

    assert plan is not None and plan.version == "9.2.0"
    assert [url for url, _ in fetch.calls].count(BRANCHES) == 1


def test_the_frozen_packages_api_is_gone():
    assert not hasattr(hoyo, "API_URL")
    with pytest.raises(dd.DirectError, match="unknown hoyo"):
        hoyo.resolve("nope_global", FakeFetch({}))
