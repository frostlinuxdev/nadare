# SPDX-License-Identifier: GPL-3.0-or-later
"""#2597: a network failure is told apart from a bad file by its type, and is not remembered."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from nadare.backends import direct_background
from nadare.core import directdl, kuropatch, vcredist
from nadare.core.download import DownloadError
from nadare.core.events import Cancel
from nadare.core.sources import dna


@pytest.fixture
def cdns(monkeypatch):
    monkeypatch.setattr(dna, "CDNS", ("https://a.example/", "https://b.example/"))
    base = "https://b.example/" + dna.PACKAGES
    return {
        base + "VersionManifest.json": json.dumps({
            "latest_version": "18001", "latest_version_number": "1.8",
            "min_supported_version": "16001",
        }).encode(),
        base + "1.8/18001/full_18001/HPatchDiffMd5.json": json.dumps({
            "hdiff_file": {"name": "full_18001.hdiff", "md5": "a" * 32, "size": 123},
            "new_size": 456,
        }).encode(),
    }


@pytest.mark.parametrize("why", ["timed out", "Connection reset by peer", "HTTP 503"])
def test_the_next_server_is_tried_when_the_first_does_not_answer(cdns, why):
    def fetch(url, headers=None):
        if url.startswith("https://a.example/"):
            raise directdl.DirectError(f"{url}: {why}") from DownloadError(why)
        return cdns[url]

    plan = dna.resolve(fetch)
    assert plan.archives[0].source.url.startswith("https://b.example/")


def test_a_bad_document_that_mentions_a_connection_is_not_papered_over(cdns):
    def fetch(url, headers=None):
        raise directdl.DirectError("the document has no 'connect' field")

    with pytest.raises(directdl.DirectError, match="no 'connect' field"):
        dna.resolve(fetch)


def test_a_failed_vcredist_download_is_tried_again_at_the_next_launch(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise DownloadError("connection reset")

    monkeypatch.setattr(vcredist._net, "http_open", offline)
    prefix = tmp_path / "pfx"
    (prefix / "drive_c" / "windows" / "system32").mkdir(parents=True)
    events: list = []
    vcredist.ensure(
        prefix, profile={}, cache_dir=tmp_path / "cache", run_in_prefix=lambda argv: 0,
        emit=events.append, cancel=Cancel(), index_pins_fn=set, index_source_fn=str,
    )
    assert any("download failed" in str(event) for event in events), events
    assert not (prefix / vcredist.FAILED_MARKER).exists()


def test_a_missing_kuro_patch_does_not_stop_the_automatic_download(monkeypatch, tmp_path):
    def gone(*args, **kwargs):
        raise directdl.DirectError("the patch list is gone")

    monkeypatch.setattr(kuropatch, "prepare", gone)
    checked: list[dict] = []
    backend = direct_background.BackgroundDownloadMixin()
    backend.background = SimpleNamespace(check_update=lambda *a, **k: checked.append(k))
    backend._direct_extra_plan = lambda plan: None
    backend._patch_fetch = None
    backend.game_tag = "wuwa"
    backend.ctx = SimpleNamespace(cancel=SimpleNamespace(raise_if_cancelled=lambda: None))
    plan = directdl.Plan("wuwa", "2", extra={kuropatch.EXTRA_KEY: {}})
    backend._check_background_update(plan, ("1", "2"), 1, None, None)
    assert checked and checked[0]["patches"] is None
