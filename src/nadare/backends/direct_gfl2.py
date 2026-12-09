# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Girls' Frontline 2 (Darkwinter and Haoplay builds), split from direct_games to keep both
under the size limit (#1601, #2297)."""

from __future__ import annotations

from typing import Any

from ..core import directdl
from ..core.backends import Option
from ..core.diskspace import human_size
from ..core.events import Event
from ..core.sources import gfl2
from . import gfl2_news
from .direct import GB, DirectBackend, game_subdir, publish_game_exports
from .webview2_signin import WebView2SignInMixin
from .wine import profile_setting


class Gfl2Backend(DirectBackend):
    kind = "direct-gfl2"
    news_source = staticmethod(gfl2_news.fetch_gfl2_news)
    official_image_hosts = gfl2_news.IMAGE_HOSTS
    game_tag = "gfl2"
    display_name = "Girls' Frontline 2: Exilium (Darkwinter build)"
    install_subdir = game_subdir("GF2Exilium")
    direct_exe = "GF2_Exilium.exe"
    launcher_names = (direct_exe,)
    install_size_hint = int(88.2 * GB)
    plan_factory = staticmethod(gfl2.resolve)
    options = DirectBackend.options + (
        Option(
            "gfl2_voice",
            "Voice language",
            "choice",
            "Nadare downloads this game's voices in one language only (#2080). Changing it "
            "makes the next Update download the new language and remove the others. A game "
            "installed before this setting existed keeps every language until you pick one.",
            default=gfl2.DEFAULT_VOICE,
            choices=(
                ("Chinese", "cn"),
                ("Japanese", "jp"),
                ("Korean", "kr"),
                ("All languages", "all"),
            ),
        ),
    )
    page_notice = (
        "This is the Darkwinter build, downloaded from Sunborn's CDN. Girls' Frontline 2 also "
        "has a separate Haoplay global build, listed on its own; the two are different "
        "installs, so pick the one you play.",
        "https://store.steampowered.com/app/3347400/",
        "Steam page",
    )

    def _voice_default(self) -> str:
        """All voices for an existing install with no saved choice (#2080), else Japanese."""
        return "all" if self._read_version_file() else gfl2.DEFAULT_VOICE

    def option_default(self, option: Option) -> Any:
        if option.key == "gfl2_voice":
            return self._voice_default()
        return super().option_default(option)

    def plan_kwargs(self) -> dict[str, Any]:
        """The voice language the profile chose (#2080); an unknown value keeps all voices.

        With no choice saved, a game installed before #2080 keeps every voice, so an Update
        never removes the language a player already uses; a new install gets the default.
        """
        voice = profile_setting(self.ctx.profile, "gfl2_voice", None)
        if voice in (None, ""):
            voice = self._voice_default()
        return {"voice": str(voice)}

    def _sync_direct(self) -> dict[str, Any]:
        voice = self.plan_kwargs()["voice"]
        summary = super()._sync_direct()
        # Remember the voice a finished install/update used so a fresh install keeps its
        # default on the next Update instead of falling back to "all" (#2297).
        if profile_setting(self.ctx.profile, "gfl2_voice", None) in (None, ""):
            try:
                self.ctx.set("gfl2_voice", voice)
            except OSError as exc:  # a read-only config must not fail a finished sync
                self.ctx.emit(Event("log", f"could not save the voice setting: {exc}"))
        try:
            gfl2.write_voice_config(self.install_dir(), voice)
        except (OSError, ValueError, directdl.DirectError) as exc:  # the download stays (#2260)
            self.ctx.emit(Event("log", f"could not set the voice in GameConfig.cfg: {exc}"))
        return summary


#: The client plus the whole game data set (every voice language); Nadare installs one.
GFL2_HAOPLAY_BYTES = int(94.0 * GB)


class Gfl2HaoplayBackend(WebView2SignInMixin, Gfl2Backend):
    """The Haoplay global build: same client layout, downloaded from Haoplay's CDN."""

    kind = "direct-gfl2-haoplay"
    # Sunborn's feed is the Darkwinter servers' (its maintenance times may not match);
    # Haoplay's site has only fixed banner images, no feed (#535, checked 2026-11-08).
    news_source = None
    official_image_hosts = DirectBackend.official_image_hosts
    game_tag = "gfl2-haoplay"
    display_name = "Girls' Frontline 2 (Haoplay global build)"
    install_subdir = game_subdir("GF2Haoplay")
    install_size_hint = GFL2_HAOPLAY_BYTES  # the client plus ~93.7 GB of game data
    plan_factory = staticmethod(gfl2.resolve_haoplay)
    #: The game only starts under umu's id 0 (``wine start /wait /unix``); a named id or a Steam
    #: app id makes Proton run it through steam.exe and it hangs. A profile ``extra_env`` wins.
    umu_id = "0"

    page_summary = (
        f"Nadare downloads the game files (about {human_size(GFL2_HAOPLAY_BYTES)}) from "
        "Haoplay's servers. If the sign-in page misbehaves, try the other Display backend in "
        "Settings."
    )
    page_notice = (
        "This is the Haoplay global build; the Darkwinter build is a separate listing. Nadare "
        "downloads the game files and the Haoplay client straight from Haoplay's servers "
        f"(no launcher), about {human_size(GFL2_HAOPLAY_BYTES)} for the whole data set. Nadare "
        "installs one voice language (Japanese by default); change it in this game's settings. "
        "Nadare installs Microsoft's WebView2 Runtime into this game's prefix for sign-in. If "
        "the sign-in page misbehaves, try the other Display backend in Settings.",
        "https://gf2.haoplay.com/",
        "Official site",
    )


publish_game_exports(__name__, globals())
