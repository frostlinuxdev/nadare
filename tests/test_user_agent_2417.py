# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2417: the launcher's User-Agent carries the build, so server logs can tell builds apart."""

from __future__ import annotations

import re

from nadare import __version__
from nadare.core import download


def test_user_agent_names_the_build():
    assert download.USER_AGENT.startswith(f"nadare-launcher/{__version__} ")


def test_user_agent_keeps_the_prefix_and_project_link():
    # Log filters and the Cloudflare counts match on the "nadare-launcher/" prefix.
    assert re.fullmatch(
        r"nadare-launcher/\S+ \(\+https://github\.com/frostlinuxdev/nadare\)", download.USER_AGENT
    )


def test_every_request_sends_it():
    request = download._request("https://index.example/holds.json")
    assert request.get_header("User-agent") == download.USER_AGENT


def test_a_caller_header_still_wins():
    request = download._request("https://x.example/", headers={"User-Agent": "other"})
    assert request.get_header("User-agent") == "other"
