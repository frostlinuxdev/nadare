# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Round 2: the answer to the site's download link, attacked from the other side (#1979).

Round 1 refused credentials, a backslash, whitespace and a non-numeric port, and turned a
malformed answer into ``InstallerLinkError``. A check that refuses too much breaks Play for
every user, so these tests ask whether a real publisher answer still gets through, and
whether the strictness also holds for the redirects the download itself follows (the same
function is the allow-list there).

"""

from __future__ import annotations

import pytest

from nadare.core.sources import silverpalace as sp

CDN = "https://p7m2vn8h.elementagames.com/lch/9fd4/abc/SilverPalace_1.2.9_2400.exe"


def _resolve(location):
    return sp.resolve_installer_url(redirect=lambda url: location)


# ------------------------------------------------- real answers must still get through
def test_an_explicit_443_port_is_the_publisher():  # held
    url = "https://p7m2vn8h.elementagames.com:443/lch/SilverPalace.exe"
    assert sp.installer_host_allowed(url) is True
    assert _resolve(url) == url


def test_an_uppercase_scheme_is_still_https():  # held
    url = "HTTPS://p7m2vn8h.elementagames.com/lch/SilverPalace.exe"
    assert sp.installer_host_allowed(url) is True
    assert _resolve(url)


def test_a_percent_encoded_path_is_kept():  # held
    url = "https://p7m2vn8h.elementagames.com/lch/Silver%20Palace%E2%82%AC.exe"
    assert _resolve(url) == url


def test_a_deeper_subdomain_of_the_publisher_is_allowed():  # held
    assert sp.installer_host_allowed("https://a.b.elementagames.com/x.exe") is True


def test_a_redirect_to_the_same_host_with_a_signed_query_is_allowed():  # held
    """The download follows the CDN's own redirects through the same function.

    A signed or tracked address is refused as *the link's answer* (no pin could name it),
    but a redirect *during* the download must pass, or every download fails.
    """
    assert sp.installer_host_allowed(CDN + "?Signature=abc&Expires=1") is True


def test_an_empty_port_is_left_to_the_client():  # held
    # "host:" with no digits is not a port; the request goes to the default 443 and the
    # returned address is what the pin has to name. Refusing it would be a needless refusal.
    url = "https://elementagames.com:/x.exe"
    assert sp.installer_host_allowed(url) is True
    assert _resolve(url) == url


# --------------------------------------------------------- hostile answers are refused
@pytest.mark.parametrize(
    "url",
    [
        "https://@elementagames.com/x.exe",  # empty userinfo
        "https://elementagames.com:99999/x.exe",  # port out of range
        "https://elementagames.com\\@evil.example/x.exe",
        "https://elementagames.com/x.exe ",
    ],
)
def test_a_hostile_answer_is_not_the_publisher_installer(url):  # held
    assert sp.installer_host_allowed(url) is False
    with pytest.raises(sp.InstallerLinkError):
        _resolve(url)


def test_a_tab_or_newline_is_removed_before_the_address_is_judged():  # held
    """Browsers strip tab/newline from an address; the parser here does the same.

    ``installer_host_allowed`` refuses a raw string holding one, but
    ``resolve_installer_url`` parses first, and the address it returns (and the pin then
    names) has none: the download is the cleaned address.
    """
    for bad in ("\t", "\n"):
        assert sp.installer_host_allowed("https://elementagames.com/x.exe" + bad) is False
        assert (
            _resolve("https://elementagames.com/x.exe" + bad) == "https://elementagames.com/x.exe"
        )


def test_an_ipv6_literal_is_not_the_publisher():  # held
    # The publisher's installer is named by DNS, never by a literal address.
    assert sp.installer_host_allowed("https://[2606:4700::1]/x.exe") is False
    with pytest.raises(sp.InstallerLinkError):
        _resolve("https://[2606:4700::1]/x.exe")


def test_a_trailing_dot_on_a_real_publisher_host_is_refused():  # held
    """Fail-closed: the same DNS name, refused. UNSURE: a false refusal if ever sent."""
    assert sp.installer_host_allowed("https://elementagames.com./x.exe") is False
    assert sp.installer_host_allowed("https://p7m2vn8h.elementagames.com./x.exe") is False


def test_an_empty_fragment_is_not_an_address_with_a_fragment():  # held
    # A bare "#" changes nothing on the wire; a real fragment is refused below.
    assert _resolve(CDN + "#") == CDN


@pytest.mark.parametrize("suffix", ["#a", "?a=1", "?"])
def test_a_fragment_or_query_is_only_accepted_when_empty(suffix):  # held
    if suffix == "?":
        assert _resolve(CDN + suffix) == CDN
        return
    with pytest.raises(sp.InstallerLinkError):
        _resolve(CDN + suffix)


@pytest.mark.parametrize(
    "url",
    [
        "https://notelementagames.com/x.exe",
        "https://elementagames.com.example/x.exe",
        "https://xelementagames.com/x.exe",
    ],
)
def test_a_lookalike_host_is_not_the_publisher(url):
    # Only the publisher's domain or a real subdomain of it (a dot before the name) counts.
    assert sp.installer_host_allowed(url) is False
