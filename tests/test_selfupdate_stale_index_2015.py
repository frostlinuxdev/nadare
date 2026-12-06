# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P08 F3 (#2015): a stale saved index is not reported as a changed download.

The index can come from the local copy (up to 30 days old) when every mirror is down, while the
release's SHA256SUMS is read live. A difference between the two then said "the release checksums
disagree with the Nadare index", which reads as tampering when only the saved copy is behind.
The update is still refused, with a message that says what happened.
"""

from __future__ import annotations

import pytest
from test_selfupdate import DIGEST, INFO, NAME

from nadare.core import indexfetch, selfupdate

OTHER = "f" * 64


def _doc(digest: str) -> dict:
    return {"schema": 1, "releases": {INFO.version: {"x86_64": {"sha256": digest}}}}


@pytest.fixture
def index(monkeypatch):
    """Serve the index through the real fetch path, saying whether it came from the cache."""
    state: dict = {}

    def fetch_json(rel, *, validate=None, **_kw):
        assert validate is None or validate(state["doc"])
        return indexfetch.IndexResult(state["doc"], state["cached"], "test")

    monkeypatch.setattr(selfupdate.indexfetch, "fetch_json", fetch_json)

    def set_index(digest: str, *, cached: bool) -> None:
        state.update(doc=_doc(digest), cached=cached)

    return set_index


def _sums(digest: str):
    return lambda url: f"{digest}  {NAME}\n"


def test_a_saved_index_that_disagrees_says_it_is_out_of_date(index):
    index(OTHER, cached=True)
    with pytest.raises(selfupdate.SelfUpdateError) as caught:
        selfupdate.expected_sha256(INFO, fetch_sums=_sums(DIGEST))
    message = str(caught.value)
    assert "saved copy" in message and "try again later" in message.lower()
    assert "disagree" not in message


def test_a_live_index_that_disagrees_is_still_refused_as_before(index):
    index(OTHER, cached=False)
    with pytest.raises(selfupdate.SelfUpdateError, match="disagree"):
        selfupdate.expected_sha256(INFO, fetch_sums=_sums(DIGEST))


@pytest.mark.parametrize("cached", [True, False])
def test_an_index_that_agrees_is_used_either_way(index, cached):
    index(DIGEST, cached=cached)
    expected = selfupdate.expected_sha256(INFO, fetch_sums=_sums(DIGEST))
    assert expected.sha256 == DIGEST and expected.source == "index"


def test_an_injected_index_document_still_works():
    expected = selfupdate.expected_sha256(
        INFO, fetch_sums=_sums(DIGEST), fetch_index=lambda: _doc(DIGEST)
    )
    assert expected.sha256 == DIGEST
