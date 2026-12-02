# SPDX-License-Identifier: GPL-3.0-or-later
"""A set CA bundle that cannot be read trusts nothing; the update receipt is atomic (audit 11-30).

P08 F9: ``NADARE_CA_BUNDLE`` names the only CAs a player trusts (a company proxy, a pinned
list). When the file was missing, HTTPS quietly moved on to certifi or the system store. Now
nothing is trusted and the log says why.
P08 F10: the self-update receipt was the one small file written with a plain ``write_text``.
"""

from __future__ import annotations

import json
import ssl

import pytest

from nadare.core import paths, selfupdate, tls


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    tls._CONTEXT_CACHE.clear()
    yield
    tls._CONTEXT_CACHE.clear()


def test_a_set_bundle_that_is_missing_trusts_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("NADARE_CA_BUNDLE", str(tmp_path / "gone.pem"))
    assert tls.ca_source() == "NADARE_CA_BUNDLE (unreadable)"
    context = tls.ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.get_ca_certs() == []
    assert context.cert_store_stats()["x509_ca"] == 0
    assert "cannot be read" in caplog.text


def test_a_readable_bundle_is_still_used(tmp_path, monkeypatch):
    import certifi

    pem = tmp_path / "ca.pem"
    pem.write_bytes(open(certifi.where(), "rb").read())
    monkeypatch.setenv("NADARE_CA_BUNDLE", str(pem))
    assert tls.ca_source() == "NADARE_CA_BUNDLE"
    assert tls.ssl_context().cert_store_stats()["x509_ca"] > 0


def test_no_bundle_set_still_uses_certifi(monkeypatch):
    monkeypatch.delenv("NADARE_CA_BUNDLE", raising=False)
    assert tls.ca_source() == "certifi"


def test_the_update_receipt_is_written_atomically(tmp_path, monkeypatch):
    writes = []
    real = selfupdate.atomicfile.write
    monkeypatch.setattr(
        selfupdate.atomicfile,
        "write",
        lambda path, *a, **k: writes.append(path) or real(path, *a, **k),
    )
    selfupdate._write_receipt(
        tmp_path / "Nadare-1.AppImage.previous", tmp_path / "Nadare-2.AppImage"
    )
    receipt = paths.state_dir() / selfupdate.RECEIPT
    assert writes == [receipt]
    assert json.loads(receipt.read_text())["new"].endswith("Nadare-2.AppImage")
