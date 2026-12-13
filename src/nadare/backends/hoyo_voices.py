# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The HoYo voice-pack choice shared by Genshin, HSR and ZZZ (#1946).

Kept out of :mod:`nadare.backends.direct_games` so that file stays under its size limit.
"""

from __future__ import annotations

from typing import Any

from ..core import hoyovoices
from ..core.backends import BackendError, Option
from ..core.sources import hoyo
from .wine import profile_setting

VOICE_OPTION = Option(
    "hoyo_voices",  # hoyovoices.OPTION_KEY
    "Voice languages",
    "multichoice",
    "The voice packs Nadare downloads (#1946). Adding a language downloads it at the next "
    "Update or Repair; removing one deletes its files then. At least one is needed.",
    default=hoyovoices.DEFAULT,
    choices=hoyovoices.LABELS,
)


def voice_plan(game_biz: str) -> staticmethod:
    """A ``plan_factory`` for ``game_biz`` that passes the chosen voice packs through (#1946)."""
    return staticmethod(lambda fetch=None, **kw: hoyo.resolve(game_biz, fetch, **kw))


def voice_predownload(game_biz: str) -> staticmethod:
    """The ``predownload_factory`` twin of :func:`voice_plan`."""
    return staticmethod(lambda fetch=None, **kw: hoyo.resolve_predownload(game_biz, fetch, **kw))


class HoyoVoicesMixin:
    """A chosen set of voice packs, and the game's own list of them (#1946)."""

    def _latest_variant(self) -> str:
        """Keep the update estimate with the voice packs it includes."""
        return "-".join(self.plan_kwargs().get("languages", hoyovoices.DEFAULT))

    def plan_kwargs(self) -> dict[str, Any]:
        """``{}`` for the default set, so plans and predownload receipts stay as before."""
        voices = hoyovoices.chosen(profile_setting(self.ctx.profile, hoyovoices.OPTION_KEY, None))
        if voices == hoyovoices.DEFAULT or not voices:
            return {}
        return {"languages": voices}

    def _check_voices(self) -> None:
        saved = profile_setting(self.ctx.profile, hoyovoices.OPTION_KEY, None)
        if not hoyovoices.chosen(saved):
            raise BackendError("choose at least one voice language in this game's settings")

    def plan(self) -> Any:
        self._check_voices()
        return super().plan()

    def predownload(self, *args: Any, **kwargs: Any) -> Any:
        self._check_voices()
        return super().predownload(*args, **kwargs)

    def _sync_direct(self) -> dict[str, Any]:
        # Capture pre-sync Sophon voice receipts before retire_packages() removes them (#2269).
        self._pre_sync_voices: tuple[str, ...] | None = hoyovoices.receipt_languages(
            self.install_dir(), self.game_tag
        )
        try:
            return super()._sync_direct()
        finally:
            self._pre_sync_voices = None

    def _record_synced_version(self, plan: Any) -> None:
        super()._record_synced_version(plan)
        try:
            hoyovoices.write_list(
                self.install_dir(),
                self.game_tag,
                hoyovoices.installed(plan),
                previously_owned=getattr(self, "_pre_sync_voices", None),
            )
        except OSError as exc:
            self.info(f"could not update the game's voice language list: {exc}")


__all__ = ["VOICE_OPTION", "HoyoVoicesMixin"]
