# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""One check for every signed document from the index: exact bytes, limits, no repeated field."""

from __future__ import annotations

import hashlib
import tempfile

import pytest

from nadare.core import holds, releasesig, signeddoc


@pytest.fixture
def signed(monkeypatch):
    """Accept the signature ``good`` over any body, and record what was checked."""
    seen = []

    def verify(data, signature, **_kw):
        seen.append(data)
        if signature != "good":
            raise releasesig.SignatureError("the signature does not match this file")

    monkeypatch.setattr(releasesig, "verify_bytes", verify)
    return seen


def test_the_exact_bytes_are_checked_and_hashed(signed):
    body = '{"a": "é"}'
    doc, digest = signeddoc.open_envelope({"body": body, "signature": "good"})
    assert doc == {"a": "é"}
    assert signed == [body.encode()]
    assert digest == hashlib.sha256(body.encode()).hexdigest()


def test_nothing_is_parsed_before_the_signature(signed, monkeypatch):
    monkeypatch.setattr(signeddoc.json, "loads", lambda *_a, **_k: pytest.fail("parsed"))
    with pytest.raises(releasesig.SignatureError):
        signeddoc.open_envelope({"body": "{}", "signature": "bad"})


@pytest.mark.parametrize(
    "envelope",
    [
        None,
        [],
        {},
        {"body": "{}"},
        {"signature": "good"},
        {"body": 1, "signature": "good"},
        {"body": "{}", "signature": b"good"},
        {"body": "", "signature": "good"},
        {"body": "{}", "signature": ""},
        {"body": " " * signeddoc.MAX_BODY + "{}", "signature": "good"},
        {"body": "{}", "signature": "g" * (signeddoc.MAX_SIGNATURE + 1)},
        {"body": '{"a": 1, "a": 2}', "signature": "good"},
    ],
)
def test_a_bad_envelope_is_refused(signed, envelope):
    with pytest.raises(ValueError):
        signeddoc.open_envelope(envelope)


def test_the_limit_counts_bytes_not_letters(signed):
    body = '"' + "é" * (signeddoc.MAX_BODY // 2) + '"'
    assert len(body) < signeddoc.MAX_BODY
    with pytest.raises(ValueError):
        signeddoc.open_envelope({"body": body, "signature": "good"})


def test_a_hold_list_with_a_repeated_field_is_refused(signed):
    body = '{"version": 1, "serial": 5, "serial": 6, "holds": []}'
    with pytest.raises(ValueError):
        holds._verified({"body": body, "signature": "good"})


def test_a_full_temporary_folder_does_not_stop_the_check(signed, monkeypatch):
    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tempfile, "TemporaryDirectory", full)
    body = '{"version": 1, "serial": 5, "holds": []}'
    assert holds._verified({"body": body, "signature": "good"})[0]["serial"] == 5


def test_a_file_and_its_bytes_get_the_same_answer(tmp_path):
    target = tmp_path / "x"
    target.write_bytes(b"data")
    for check, value in ((releasesig.verify_detached, target), (releasesig.verify_bytes, b"data")):
        with pytest.raises(releasesig.SignatureError):
            check(value, "")
