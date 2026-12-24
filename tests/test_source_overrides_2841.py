# SPDX-License-Identifier: GPL-3.0-or-later
"""#2841: the signed Kuro source overrides: the reader, the tool that writes them, the report line.

Signed with a throwaway key in the format gpg writes, so no test needs gpg or the network.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from test_release_signature import sign as pgp_sign

from nadare.core import directdl, download, indexfetch, releasesig
from nadare.core.sources import overrides

ROOT = Path(__file__).resolve().parents[1]
GOOD = "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/G153/x/index.json"
WITH_KEY = "https://prod-alicdn-gamestarter.kurogame.com/launcher/game/G153/50004_{key}/index.json"
KEY = Ed25519PrivateKey.generate()
FINGERPRINT = bytes(range(20))


def _sign(body: bytes) -> str:
    return pgp_sign(body, KEY, FINGERPRINT)


@pytest.fixture(autouse=True)
def test_key(monkeypatch):
    pinned = releasesig.PinnedKey(
        FINGERPRINT.hex().upper(),
        KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
    )
    monkeypatch.setattr(releasesig.verify_detached, "__kwdefaults__", {"key": pinned})


@pytest.fixture
def tool(monkeypatch):
    spec = importlib.util.spec_from_file_location("sources_tool", ROOT / "scripts/sources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "gpg_sign", _sign)
    monkeypatch.setattr(module, "resolves", lambda game, source: "4.0.0")
    return module


@pytest.fixture
def served(monkeypatch, tmp_path):
    """Serve what the test puts in ``served["file"]`` as the index's sources.json."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("NADARE_INDEX_BASE", "https://idx.example/")
    state: dict = {"file": None}

    def answer(url, timeout=10, *a, **k):
        if state["file"] is None:
            raise download.HTTPStatusError("HTTP 404", status=404)
        return state["file"].read_bytes()

    monkeypatch.setattr(indexfetch, "open_bytes", answer)
    return state


def _set(tool, path, *extra, game="wuwa", reader="kuro-bundle", url=GOOD):
    return tool.main(["set", str(path), "--game", game, "--reader", reader, "--url", url, *extra])


def test_what_the_tool_writes_is_what_nadare_reads(tool, served, tmp_path):
    served["file"] = tmp_path / "sources.json"
    assert _set(tool, served["file"]) == 0
    assert _set(
        tool, served["file"], "--key", "abcdefgh12", game="pgr", reader="kuro-token", url=WITH_KEY
    ) == 0
    assert overrides.lookup("wuwa") == overrides.Source("kuro-bundle", GOOD)
    assert overrides.lookup("pgr") == overrides.Source(
        "kuro-token", WITH_KEY.replace("{key}", "abcdefgh12")
    )

    assert tool.main(["remove", str(served["file"]), "wuwa"]) == 0
    assert overrides.lookup("wuwa") is None
    assert overrides.lookup("pgr") is not None


@pytest.mark.parametrize(
    ("url", "extra"),
    [
        ("https://example.org/index.json", ()),
        (GOOD.replace("https", "http"), ()),
        (WITH_KEY, ()),
        (GOOD, ("--key", "abcdefgh12")),
        (WITH_KEY, ("--key", "no/slash!")),
    ],
)
def test_a_row_nadare_would_ignore_is_not_written(tool, tmp_path, capsys, url, extra):
    path = tmp_path / "sources.json"
    assert _set(tool, path, *extra, url=url) == 1
    assert not path.exists()
    assert "nothing written" in capsys.readouterr().err


def test_an_address_that_does_not_resolve_is_not_written(tool, tmp_path, monkeypatch, capsys):
    path = tmp_path / "sources.json"
    assert _set(tool, path) == 0
    before = path.read_bytes()

    def broken(game, source):
        raise directdl.DirectError("HTTP 404")

    monkeypatch.setattr(tool, "resolves", broken)
    assert _set(tool, path, url=GOOD.replace("/x/", "/y/")) == 1
    assert path.read_bytes() == before
    assert "HTTP 404" in capsys.readouterr().err


def test_a_signature_by_another_key_is_not_written(tool, tmp_path, monkeypatch):
    other = Ed25519PrivateKey.generate()
    monkeypatch.setattr(tool, "gpg_sign", lambda body: pgp_sign(body, other, FINGERPRINT))
    path = tmp_path / "sources.json"
    assert _set(tool, path) == 1
    assert not path.exists()


def test_the_tool_does_not_build_on_a_file_that_was_changed(tool, tmp_path):
    path = tmp_path / "sources.json"
    assert _set(tool, path) == 0
    envelope = json.loads(path.read_text())
    envelope["body"] = envelope["body"].replace("/x/", "/z/")
    path.write_text(json.dumps(envelope))
    before = path.read_bytes()
    assert tool.main(["check", str(path)]) == 1
    assert _set(tool, path, game="pgr") == 1
    assert path.read_bytes() == before


def test_check_says_what_resolves(tool, tmp_path, capsys):
    path = tmp_path / "sources.json"
    _set(tool, path)
    capsys.readouterr()
    assert tool.main(["check", str(path)]) == 0
    out = capsys.readouterr().out
    assert "wuwa" in out and "4.0.0" in out


def test_nadare_ignores_a_changed_file(tool, served, tmp_path):
    served["file"] = tmp_path / "sources.json"
    _set(tool, served["file"])
    assert overrides.lookup("wuwa") is not None
    served["file"].write_text(served["file"].read_text().replace("/x/", "/z/"))
    assert overrides.lookup("wuwa") is None  # nor the good copy saved before


# ---- the support report --------------------------------------------------------------------
def _report(kind):
    from nadare.core import report

    config = {"active_profile": "p", "profiles": {"p": {"backend": kind}}}
    return report.build_report(config, run_command=lambda *a, **k: "")


def test_the_report_names_an_override_in_use(tool, served, tmp_path):
    served["file"] = tmp_path / "sources.json"
    _set(tool, served["file"])
    assert f"Download source: override, kuro-bundle {GOOD}" in _report("direct-wuwa")
    assert "Download source: built in" in _report("direct-pgr")


def test_the_report_asks_nothing_for_other_games(monkeypatch):
    monkeypatch.setattr(overrides, "lookup", lambda game: pytest.fail("asked"))
    assert "Download source" not in _report("direct-bd2")
