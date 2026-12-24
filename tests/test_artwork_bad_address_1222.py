# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A malformed image address is skipped, and the next source is still tried."""

from __future__ import annotations

import pytest

from nadare.core import artwork

BAD = ["https://cdn.example:abc/x.png", "https://[bad/x.png", "https://cdn.example:99999/x.png"]


@pytest.mark.parametrize("url", BAD)
@pytest.mark.parametrize("hosts", [(), ("cdn.example",)])
def test_a_malformed_address_is_refused_not_raised(url, hosts):
    assert artwork.host_allowed(url, hosts) is False


@pytest.mark.parametrize("url", BAD)
def test_the_next_cover_is_used_after_a_malformed_address(url, tmp_path, monkeypatch):
    good = "https://cdn.example/good.png"
    cover = tmp_path / "good.png"
    asked = []

    def store(address, _slug, _kind, **_kwargs):
        asked.append(address)
        return cover

    monkeypatch.setattr(artwork, "_cached", lambda *_a: None)
    monkeypatch.setattr(artwork, "_index_art", lambda *_a, **_k: None)
    monkeypatch.setattr(artwork, "_catalog_candidates", lambda *_a: iter([url, good]))
    monkeypatch.setattr(artwork, "_store", store)

    assert artwork.fetch({"title": "Some Game"}) == cover
    assert asked == [good]
