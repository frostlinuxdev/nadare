# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2041: a game's required launch arguments survive the player's own Launch arguments, and a
list value round-trips through Settings unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import backends, launchargs

AZUR = "azurpromilia-jp-yostar"
START = "-start=azurpromilia_launcher"
TARGET = Path("/games/AzurPromiliaJP.exe")


def azur(tmp_path, profile=None):
    return backends.get(AZUR)(make_context(tmp_path, AZUR, profile or {}))


# ---- core helpers --------------------------------------------------------------------
def test_required_args_stay_unless_the_player_gives_the_same_switch():
    req = ("-FeatureLevelES31", "-ChannelID=seasun")
    assert launchargs.with_required(req, []) == list(req)
    assert launchargs.with_required(req, ["-dx11"]) == list(req)
    # The same switch given by the player wins (its value too); case does not matter.
    assert launchargs.with_required(req, ["-channelid=other"]) == ["-FeatureLevelES31"]
    assert launchargs.with_required(req, ["-FeatureLevelES31"]) == ["-ChannelID=seasun"]


@pytest.mark.parametrize(
    "raw, args",
    [
        (None, []),
        ("", []),
        ("  ", []),
        ("-a -b", ["-a", "-b"]),
        ('-a "x y"', ["-a", "x y"]),
        (["-a", "x y"], ["-a", "x y"]),
        # Text an older Settings wrote from a list: read back as that list, not "[-a]".
        ("['-start=azurpromilia_launcher']", [START]),
        ("['-a', 'x y']", ["-a", "x y"]),
        # Not a list of strings: plain shell text.
        ("[1, 2]", ["[1,", "2]"]),
    ],
)
def test_parse(raw, args):
    assert launchargs.parse(raw) == args


@pytest.mark.parametrize(
    "raw, text",
    [
        (None, ""),
        ("-a -b", "-a -b"),
        ([START], START),
        (["-a", "x y"], "-a 'x y'"),
        ("['-start=azurpromilia_launcher']", START),
    ],
)
def test_to_text(raw, text):
    assert launchargs.to_text(raw) == text
    assert launchargs.parse(text) == launchargs.parse(raw)


# ---- Azur -------------------------------------------------------------------------------
def test_azur_keeps_its_start_arg_next_to_the_players_args(tmp_path):
    game = azur(tmp_path, {"launch_args": "-force-d3d12"})
    assert game._direct_argv(TARGET) == [str(TARGET), "-force-d3d12", START]


def test_azur_start_arg_is_not_doubled(tmp_path):
    game = azur(tmp_path, {"launch_args": [START]})
    assert game._direct_argv(TARGET) == [str(TARGET), START]


def test_azur_text_left_by_an_older_settings_save_still_starts(tmp_path):
    game = azur(tmp_path, {"launch_args": "['-start=azurpromilia_launcher']"})
    assert game._direct_argv(TARGET) == [str(TARGET), START]


# ---- Snowbreak --------------------------------------------------------------------------
class _Snow:
    @staticmethod
    def make(args):
        from nadare.backends.direct import SnowbreakBackend

        class Fake(SnowbreakBackend):
            def __init__(self, a):
                self._a = a

            def _extra_args(self, key):
                return list(self._a)

        return Fake(args)


def test_snowbreak_keeps_the_feature_level_with_player_args():
    from nadare.backends.direct import SnowbreakBackend

    assert _Snow.make(["-dx11"]).launch_extra_args() == list(SnowbreakBackend.snowbreak_args)
    assert _Snow.make(["-ChannelID=other"]).launch_extra_args() == ["-FeatureLevelES31"]
