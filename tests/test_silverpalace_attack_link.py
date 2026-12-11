# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Hostile and odd answers from the official site's download link (#1979).

``resolve_installer_url`` is the only gate for the first URL of the installer download,
so it must either return an address that is really the publisher's installer or raise
``InstallerLinkError``. The index pin then has to name exactly that address. A test that
fails here is a bug in one of those two gates; a ``# held`` test records a case they
already get right.
"""

from __future__ import annotations

import pytest

from nadare.core import archivepins, installerpins
from nadare.core.backends import BackendError
from nadare.core.sources import silverpalace as sp

CDN_EXE = "https://p7m2vn8h.elementagames.com/lch/9fd4/abc/SilverPalace_1.2.9_2400.exe"


def _resolve(location):
    return sp.resolve_installer_url(redirect=lambda url: location)


# ------------------------------------------------------- the host allow-list
def test_a_netloc_whose_port_is_not_a_number_is_not_the_publisher():
    # ``elementagames.com:8080.evil`` reads as host+port, but the port is junk. The
    # textual netloc is not a publisher address, so it must not be taken for one.
    url = "https://elementagames.com:8080.evil.example/x/SilverPalace.exe"
    assert sp.installer_host_allowed(url) is False
    with pytest.raises(sp.InstallerLinkError):
        _resolve(url)


def test_a_backslash_in_the_host_is_not_a_subdomain_of_the_publisher():
    # Browsers (and some parsers) treat "\" as "/", so this URL's real host is
    # evil.example; only Linux's urlparse keeps it inside the netloc. It must not pass
    # as "under elementagames.com".
    url = r"https://evil.example\.elementagames.com/x/SilverPalace.exe"
    assert sp.installer_host_allowed(url) is False
    with pytest.raises(sp.InstallerLinkError):
        _resolve(url)


def test_a_redirect_to_a_malformed_url_is_refused_with_the_links_own_error():
    # urlparse itself raises ValueError for this. ensure_launcher only turns
    # InstallerLinkError into "cannot find the launcher installer", so anything else
    # escapes Play as an unexpected exception.
    with pytest.raises(sp.InstallerLinkError):
        _resolve("https://[::1/x/SilverPalace.exe")


def test_a_punycode_or_homograph_host_is_not_the_publisher():
    for host in ("xn--lmentagames-18a.com", "\u0435lementagames.com"):  # Cyrillic "е"
        with pytest.raises(sp.InstallerLinkError):
            _resolve(f"https://{host}/x/SilverPalace.exe")


def test_credentials_in_the_link_are_not_a_publisher_installer():
    # The module's own game-file check refuses userinfo (host_allowed); the installer
    # check must agree, or a login rides along in the download and in the pin.
    with pytest.raises(sp.InstallerLinkError):
        _resolve("https://someone:secret@elementagames.com/x/SilverPalace.exe")


def test_a_link_with_a_raw_space_is_not_a_request_target():
    # A space is not valid in an HTTP request target: the download would fail with a
    # cryptic InvalidURL after the pin check accepted this string.
    with pytest.raises(sp.InstallerLinkError):
        _resolve("https://p7m2vn8h.elementagames.com/lch/Silver Palace.exe")


# ------------------------------------------------------------------ held cases
def test_a_trailing_dot_on_the_publisher_host_is_refused():  # held
    # Same DNS name, but refused: fail-closed. Costs an install only if the site ever
    # publishes such a link.
    assert sp.installer_host_allowed("https://elementagames.com./x.exe") is False
    with pytest.raises(sp.InstallerLinkError):
        _resolve("https://elementagames.com./x.exe")


def test_an_uppercase_extension_and_an_empty_query_are_fine():  # held
    assert _resolve(CDN_EXE.replace(".exe", ".EXE") + "?") == CDN_EXE.replace(".exe", ".EXE")


@pytest.mark.parametrize(
    "location",
    [
        CDN_EXE + "?a=1",  # a signed address changes on every request
        CDN_EXE + "#frag",
        "//p7m2vn8h.elementagames.com/x.exe",  # scheme-relative: no scheme
        "/x.exe",  # relative: redirect_location resolves those upstream
        "https://p7m2vn8h.elementagames.com/x.exe/",
        "https://p7m2vn8h.elementagames.com/x.zip",
        "",
        " ",
    ],
)
def test_a_link_that_is_not_a_plain_publisher_exe_is_refused(location):  # held
    with pytest.raises(sp.InstallerLinkError):
        _resolve(location)


def test_a_non_string_or_failing_answer_is_wrapped():  # held
    for bad in (None, b"https://elementagames.com/x.exe", 42):
        with pytest.raises(sp.InstallerLinkError):
            sp.resolve_installer_url(redirect=lambda url, bad=bad: bad)

    def broken(url):
        raise OSError("no route to host")

    with pytest.raises(sp.InstallerLinkError, match="no route"):
        sp.resolve_installer_url(redirect=broken)


# ------------------------------------------------------------------- the index pin
def _pin(monkeypatch, url=CDN_EXE):
    pin = archivepins.pin_from_bytes(url, b"installer bytes", archivepins.PIN_BLOCK)
    monkeypatch.setattr(archivepins, "load", lambda tag: {"installer": pin})
    return pin


def test_the_pin_must_name_the_exact_resolved_url(monkeypatch):  # held
    _pin(monkeypatch)
    tag = sp.INSTALLER_PIN_TAG
    assert installerpins.pin_for(tag, CDN_EXE) is not None
    for near in (CDN_EXE + "?", CDN_EXE + "/", CDN_EXE.upper(), CDN_EXE.replace(".com", ".com.")):
        assert installerpins.pin_for(tag, near) is None
        with pytest.raises(BackendError, match="checksum"):
            installerpins.require(tag, near, entry="Silver Palace")


def test_a_pin_describing_two_files_is_refused(monkeypatch):  # held
    pin = _pin(monkeypatch)
    two = archivepins.ArchivePin(pin.block_size, (pin.parts[0], pin.parts[0]))
    monkeypatch.setattr(archivepins, "load", lambda tag: {"installer": two})
    with pytest.raises(BackendError, match="checksum"):
        installerpins.require(sp.INSTALLER_PIN_TAG, CDN_EXE)
