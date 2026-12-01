# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The sign-in window helper this release pins (b29: the first published one).

Where there is no system WebKitGTK (Steam Deck, the Flatpak), the one-click sign-in window is a
download. The release names the one build it trusts: its address and its SHA-256 are part of
Nadare's own signed code, so they must be complete, on a host Nadare downloads from, and in the
form the publish step uploads (repository nadare-extras, tag webview-<version>).
"""

from __future__ import annotations

import re

from nadare.core import selfupdate, signin_helper

PIN = signin_helper.PIN
REPO = "https://github.com/frostlinuxdev/nadare-extras"


def test_the_release_pins_a_published_helper():
    assert PIN.published


def test_the_pin_points_at_the_helper_repository_release_asset():
    name = f"nadare-webview-{PIN.version}-x86_64.tar.gz"
    assert PIN.url == f"{REPO}/releases/download/webview-{PIN.version}/{name}"


def test_the_pinned_address_is_one_nadare_downloads_from():
    assert selfupdate.download_host_allowed(PIN.url)


def test_the_pin_carries_a_real_hash_and_size():
    assert re.fullmatch(r"[0-9a-f]{64}", PIN.sha256)
    assert PIN.sha256 != "0" * 64
    # The 22.04 build is ~160 MB; the offer shows this size before asking.
    assert 50_000_000 < PIN.size < 400_000_000
