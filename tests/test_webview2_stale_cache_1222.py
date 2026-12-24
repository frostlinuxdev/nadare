# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A saved WebView2 installer that is no longer accepted is replaced in the same install (#2688)."""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path

import pytest

from nadare.core import graphics, webview2
from nadare.core.backends import BackendError
from nadare.core.events import Cancel

GOOD = b"MZ new installer"
NAME = "MicrosoftEdgeWebView2RuntimeInstallerX64.exe"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(graphics, "has_display", lambda: True)
    cache = tmp_path / "cache"
    cache.mkdir()
    state = {"ran": [], "downloads": 0, "serve": GOOD}

    def verify(path: Path) -> None:
        if path.read_bytes() != GOOD:
            path.unlink(missing_ok=True)
            raise BackendError("did not pass", webview2.EXIT_WEBVIEW2_FAILED)

    def download(_url: str, tmp: Path, inst: Path) -> None:
        state["downloads"] += 1
        tmp.write_bytes(state["serve"])
        verify(tmp)
        tmp.replace(inst)

    def ensure() -> None:
        webview2.ensure(
            tmp_path / "prefix",
            profile={},
            cache_dir_fn=lambda: cache,
            run_in_prefix=lambda args: state["ran"].append(Path(args[0]).read_bytes()) or 0,
            emit=lambda _event: None,
            cancel=Cancel(),
            constant=None,
            url="https://go.microsoft.com/x",
            installed_fn=lambda: bool(state["ran"]),
            pin_fn=lambda: hashlib.sha256(GOOD).hexdigest(),
            index_pins_fn=set,
            index_source_fn=str,
            overridden_fn=lambda: False,
            verify_fn=verify,
            download_fn=download,
            installer_environment=contextlib.nullcontext,
            activity_label=lambda _text: contextlib.nullcontext(),
            explain=str,
        )

    return state, cache / NAME, ensure


def test_an_outdated_saved_installer_is_downloaded_again(world):
    state, saved, ensure = world
    saved.write_bytes(b"MZ old installer")
    ensure()
    assert state["downloads"] == 1
    assert state["ran"] == [GOOD]
    assert saved.read_bytes() == GOOD


def test_a_good_saved_installer_is_not_downloaded_again(world):
    state, saved, ensure = world
    saved.write_bytes(GOOD)
    ensure()
    assert state["downloads"] == 0
    assert state["ran"] == [GOOD]


def test_nothing_runs_when_the_new_download_is_not_accepted_either(world):
    state, saved, ensure = world
    saved.write_bytes(b"MZ old installer")
    state["serve"] = b"MZ something else"
    with pytest.raises(BackendError):
        ensure()
    assert state["ran"] == []
    assert not saved.exists()
