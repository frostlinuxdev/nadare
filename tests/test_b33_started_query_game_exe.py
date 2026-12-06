# SPDX-License-Identifier: GPL-3.0-or-later
"""Playing starts when the game binary Nadare launched is seen, not only its stub (#2259).

Wuthering Waves is started as ``Client-Win64-Shipping.exe``; its launcher stub
``Wuthering Waves.exe`` is never run. Duet Night Abyss runs a short stub before its shipping
binary. Since #2163 the start watch matches executable names only, so it must name the game
binary as well, or the page stays on "Starting" for the whole session.
"""

from __future__ import annotations

import pytest
from _backend_helpers import make_context, write_exe

from nadare.backends.direct import DnaBackend
from nadare.backends.direct_wuwa import WutheringWavesBackend
from nadare.backends.wine import _query_matches


def _installed(cls, tmp_path):
    """A backend whose install folder holds the launcher stub, as a real install does."""
    backend = cls(make_context(tmp_path, cls.kind, {"title": "t"}))
    for name in cls.launcher_names:
        write_exe(backend.install_dir() / name, "MZ")
    assert backend.find_launcher() is not None
    return backend


@pytest.mark.parametrize(
    "cls,exe",
    [
        (WutheringWavesBackend, "Client-Win64-Shipping.exe"),
        (DnaBackend, "EM-Win64-Shipping.exe"),
    ],
)
def test_the_game_binary_counts_as_started(cls, exe, tmp_path):
    backend = _installed(cls, tmp_path)
    query = backend._started_query()
    env = {"WINEPREFIX": str(backend.prefix())}
    assert _query_matches(query, [f"Z:\\games\\x\\{exe}"], env)


def test_a_process_of_another_prefix_does_not_count(tmp_path):
    backend = _installed(WutheringWavesBackend, tmp_path)
    env = {"WINEPREFIX": str(tmp_path / "other-prefix")}
    assert not _query_matches(backend._started_query(), ["Client-Win64-Shipping.exe"], env)


def test_the_umu_wrapper_still_does_not_count(tmp_path):
    backend = _installed(WutheringWavesBackend, tmp_path)
    env = {"WINEPREFIX": str(backend.prefix())}
    assert not _query_matches(backend._started_query(), ["/usr/bin/umu-run", "x.exe"], env)


def test_wuwa_started_query_requires_game_binary_when_stub_exe_is_absent(tmp_path):
    """Without Wuthering Waves.exe, _started_query names the shipping binary (#2269)."""
    backend = WutheringWavesBackend(
        make_context(tmp_path, WutheringWavesBackend.kind, {"title": "t"})
    )
    assert backend.find_launcher() is None
    query = backend._started_query()
    env = {"WINEPREFIX": str(backend.prefix())}
    assert query.require_name is True
    assert "Client-Win64-Shipping.exe" in query.names
    assert _query_matches(query, ["Z:\\games\\x\\Client-Win64-Shipping.exe"], env)
    assert not _query_matches(query, ["/usr/bin/umu-run", "x.exe"], env)


def test_started_query_keeps_unrestricted_fallback_when_no_names_are_known(tmp_path, monkeypatch):
    """With no launcher exe or first_frame_process_names, require_name stays False (#2269)."""
    backend = WutheringWavesBackend(
        make_context(tmp_path, WutheringWavesBackend.kind, {"title": "t"})
    )
    monkeypatch.setattr(backend, "first_frame_process_names", ())
    query = backend._started_query()
    assert query.names == ()
    assert query.match == ""
    assert query.require_name is False
