# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The cover cache: any title gives a usable file name, and old news pictures go."""

from __future__ import annotations

import os
import time

import pytest

from nadare.core import artwork


@pytest.fixture
def covers():
    folder = artwork.cache_dir()
    folder.mkdir(parents=True)
    return folder


def test_a_very_long_title_still_has_a_cover_file(covers):
    profile = {"title": "A long pasted text " * 40}
    assert artwork.cached_art(profile, None, "cover") is None
    longest = f"{artwork.slug(profile)}-news-{'0' * 16}-thumb.webp.src.4194304.{'0' * 32}.part"
    (covers / longest).touch()  # the longest name built from it fits too


def test_two_long_titles_do_not_share_a_cover():
    start = "The same long beginning " * 20
    assert artwork.slug({"title": start + "one"}) != artwork.slug({"title": start + "two"})


def test_ordinary_titles_keep_their_file_name():
    assert artwork.slug({"title": "Honkai: Star Rail"}) == "honkai-star-rail"
    assert artwork.slug({"title": "a" * 100}) == "a" * 100


def test_a_library_with_a_very_long_title_opens(covers):
    from nadare.gui.library import recent_art_candidates

    assert recent_art_candidates({"title": "x" * 400}) == []


def test_old_news_pictures_are_removed(covers):
    news = "zenless-zone-zero-news-0123456789abcdef-thumb.webp"
    old = time.time() - 120 * 24 * 3600
    gone = [covers / news, covers / f"{news}.src"]
    kept_old = [
        covers / "zenless-zone-zero-cover.webp",
        covers / "zenless-zone-zero-official-hero.webp",
        covers / "my-news-thumb.webp",
    ]
    for path in (*gone, *kept_old):
        path.write_bytes(b"x")
        os.utime(path, (old, old))
    recent = covers / "zenless-zone-zero-news-fedcba9876543210-thumb.webp"
    recent.write_bytes(b"x")

    artwork._cleanup_stale_cache_parts(covers)

    assert not any(path.exists() for path in gone)
    assert all(path.exists() for path in (*kept_old, recent))
