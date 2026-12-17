# SPDX-License-Identifier: GPL-3.0-or-later
"""#2506: redact_for_share username collisions, app-log email scrubbing, and MD5 preservation."""

from __future__ import annotations

import logging

from nadare.core import events, logview, report
from nadare.core.logging import MaskingFilter


def test_redact_for_share_deck_keeps_prose_and_redacts_paths_and_accounts() -> None:
    text = (
        "Running in Steam Deck mode\n"
        "Install dir: /home/deck/Games/NTE\n"
        r"Prefix path: C:\Users\deck\AppData\Local\Game" + "\n"
        r"Wine drive: Z:\home\deck\prefix" + "\n"
        "Account: user=deck login=deck\n"
        "SSH: deck@steambox\n"
    )
    out = report.redact_for_share(text, username="deck", home="/home/deck", hostname="steambox")
    assert "Steam Deck mode" in out
    assert "/home/deck" not in out
    assert r"C:\Users\deck" not in out
    assert r"Z:\home\deck" not in out
    assert "user=deck" not in out
    assert "deck@" not in out
    assert "steambox" not in out
    assert "USER" in out


def test_redact_for_share_wine_game_runner_keep_prose_and_redact_paths() -> None:
    for uname, prose in (
        ("wine", "wine: starting game in Wine 9.0"),
        ("game", "Checking game files in folder"),
        ("runner", "Runner: GE-Proton10-25"),
    ):
        text = f"{prose}\nPath: /home/{uname}/Games\nWin: C:\\Users\\{uname}\\save\n"
        out = report.redact_for_share(
            text, username=uname, home=f"/home/{uname}", hostname="myhost"
        )
        assert prose in out, f"prose corrupted for username={uname}: {out!r}"
        assert f"/home/{uname}" not in out
        assert f"C:\\Users\\{uname}" not in out


def test_redact_for_share_non_common_username_redacted_standalone() -> None:
    text = "Owned by kestrel at /home/kestrel/data\n"
    out = report.redact_for_share(text, username="kestrel", home="/home/kestrel", hostname="box")
    assert "kestrel" not in out
    assert "Owned by USER at ~/data" in out


def test_redact_for_share_masks_secrets_jwts_emails_phones_and_game_ids() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXNpZ25hdHVyZQ"
    text = (
        f"password=hunter2 token={jwt}\n"
        "contact alice.bob@example.com or +49 151 2345 6789\n"
        "server 8.8.8.8 uid=99887766\n"
    )
    out = report.redact_for_share(
        text, username="alice", home="/home/alice", hostname="myhost", game_log=True
    )
    assert "hunter2" not in out
    assert jwt not in out
    assert "alice.bob@example.com" not in out
    assert "<email>" in out
    assert "+49 151 2345 6789" not in out
    assert "<phone>" in out
    assert "8.8.8.8" not in out
    assert "<ip>" in out
    assert "99887766" not in out


def test_logview_redacted_uses_redact_for_share(monkeypatch) -> None:
    monkeypatch.setenv("USER", "deck")
    monkeypatch.setenv("HOME", "/home/deck")
    out = logview.redacted("Steam Deck at /home/deck/Games call +1 (555) 010-9999")
    assert "Steam Deck" in out
    assert "/home/deck" not in out
    assert "<phone>" in out


def test_masking_filter_scrubs_emails_in_app_log() -> None:
    filt = MaskingFilter()
    rec = logging.LogRecord(
        name="nadare.core.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Signed in as %s",
        args=("player.one@example.org",),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = rec.getMessage()
    assert "player.one@example.org" not in rendered
    assert "<email>" in rendered


def test_on_disk_mask_keeps_md5_hashes_intact_but_masks_secrets() -> None:
    md5_lo = "d41d8cd98f00b204e9800998ecf8427e"
    md5_hi = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
    non_hex_secret = "abcdefghijklmnopqrstuvwxyz012345"
    line = f"verified pak0.ucas md5={md5_lo} expected={md5_hi} token={md5_lo} raw={non_hex_secret}"
    masked = events.mask(line)
    assert f"md5={md5_lo}" in masked
    assert f"expected={md5_hi}" in masked
    assert f"token={md5_lo}" not in masked
    assert "token=<redacted>" in masked
    assert non_hex_secret not in masked
