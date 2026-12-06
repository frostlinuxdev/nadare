# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Petit Planet direct backend (#2270), kept out of direct_games to stay under the size limit."""

from __future__ import annotations

from ..core import hoyoconfig
from . import hoyo_art, hoyo_news
from .direct import GB, DirectBackend, game_subdir, publish_game_exports
from .hoyo_voices import VOICE_OPTION, HoyoVoicesMixin, voice_plan, voice_predownload


class PetitPlanetBackend(HoyoVoicesMixin, DirectBackend):
    kind = "direct-petit-planet"
    imported_version_reader = staticmethod(hoyoconfig.read_game_version)
    game_tag = "petit-planet"
    display_name = "Petit Planet"
    install_subdir = game_subdir("PetitPlanet")
    direct_exe = "PetitPlanet.exe"
    launcher_names = (direct_exe,)
    download_size_hint = int(13.9 * GB)
    install_size_hint = int(15.2 * GB)
    news_source = staticmethod(hoyo_news.fetch_petit_planet_news)
    official_image_hosts = hoyo_news.IMAGE_HOSTS
    art_source = staticmethod(hoyo_art.fetch_petit_planet_art)
    art_image_hosts = hoyo_art.IMAGE_HOSTS
    options = DirectBackend.options + (VOICE_OPTION,)
    plan_factory = voice_plan("hyg_global")
    supports_predownload = True
    predownload_factory = voice_predownload("hyg_global")


publish_game_exports(__name__, globals())
