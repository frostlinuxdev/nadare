# SPDX-License-Identifier: GPL-3.0-or-later
"""#2856: the next NTE version downloads ahead while the game stays playable.

The live branch's config names the coming branch and version (``PreReleaseStatus`` is
``start`` while the window is open, ``end`` after the release). What is fetched is what the
update needs: the patches that turn installed objects into the new ones, and the whole new
object where no patch fits. The update then takes both from the cache.
"""

from __future__ import annotations

import dataclasses
import hashlib

import pytest
from _backend_helpers import make_context, write_exe
from _httpserver import Server
from test_lastdiff_chains_2499 import (
    BASE,
    END,
    FIRST,
    MIDDLE,
    ROOT,
    SECOND,
    _path,
    _plan,
)
from test_nte_source import CDNS, RES, RES150, FakeFetch, _resconfig, fx

from nadare.backends.direct import NteDirectBackend
from nadare.core import directdl as dd
from nadare.core import lastdiff
from nadare.core.sources import nte


def cfg(version, *, pre=None, hand_on=None) -> bytes:
    body = f"<ResVersion>{version}</ResVersion>"
    if pre:
        branch, ahead, status = pre
        body += (
            f"<PreReleaseBranch>{branch}</PreReleaseBranch>"
            f"<PreReleaseVersion>{ahead}</PreReleaseVersion>"
            f"<PreReleaseStatus>{status}</PreReleaseStatus>"
        )
    if hand_on:
        body += f"<ResConfig>{_resconfig(hand_on)}</ResConfig>"
    return f'<?xml version="1.0" ?><config>{body}</config>'.encode()


def routes(live: bytes, ahead: str = "1.5.5") -> dict:
    return {
        nte.ENTRY_CONFIG_URL: fx("nte_config_entry.xml"),
        RES + "/Version/Windows/config.xml": live,
        f"{RES150}/Version/Windows/version/{ahead}/ResList.bin.zip": fx("nte_ResList.bin.zip"),
    }


@pytest.mark.parametrize("hand_on", [None, "PC_150"])
def test_an_open_window_gives_the_next_version(hand_on):
    live = cfg("1.4.11", pre=("PC_150", "1.5.5", "start"), hand_on=hand_on)
    plan = nte.resolve_predownload(FakeFetch(routes(live)))
    assert plan is not None and plan.version == "1.5.5"
    assert all(f.url.startswith(RES150 + "/Res/") for f in plan.files)


@pytest.mark.parametrize(
    "live",
    [
        cfg("1.4.11"),
        cfg("1.4.11", pre=("PC_150", "1.5.5", "end")),
        cfg("1.4.11", pre=("PC_150", "1.5.5", "")),
        cfg("1.4.11", pre=("PC_150", "", "start")),
        cfg("1.4.11", pre=("", "1.5.5", "start")),
        cfg("1.4.11", pre=("PC_140", "1.4.11", "start")),
    ],
)
def test_no_window_means_no_predownload(live):
    f = FakeFetch(routes(live))
    assert nte.resolve_predownload(f) is None
    assert not any("ResList" in url for url in f.calls)


@pytest.mark.parametrize("pre", [("../PC", "1.5.5", "start"), ("PC_150", "1.5/..", "start")])
def test_a_window_nadare_cannot_read_is_refused(pre):
    with pytest.raises(dd.DirectError):
        nte.resolve_predownload(FakeFetch(routes(cfg("1.4.11", pre=pre))))


def test_the_second_host_is_asked_when_the_first_does_not_answer():
    live = cfg("1.4.11", pre=("PC_150", "1.5.5", "start"))
    second = {
        url if url == nte.ENTRY_CONFIG_URL else url.replace(CDNS[0], CDNS[1]): body
        for url, body in routes(live).items()
    }

    def fetch(url, headers=None):
        if url not in second:
            raise dd.DirectError(f"404 {url}")
        return second[url]

    plan = nte.resolve_predownload(fetch)
    assert plan is not None and plan.files[0].url.startswith(CDNS[1] + "/PC_150/")


# --- what is fetched, and that the update uses it -----------------------------------------------
@pytest.fixture
def served():
    server = Server({_path(obj): obj for obj in (FIRST, SECOND, END, MIDDLE)})
    yield server
    server.close()


def local(plan: dd.Plan, server: Server) -> dd.Plan:
    def move(rf):
        return dataclasses.replace(rf, url=server.url + rf.url.removeprefix(ROOT))

    rows = tuple(dataclasses.replace(r, patch=move(r.patch)) for r in lastdiff.rows_of(plan))
    return dataclasses.replace(
        plan, files=tuple(map(move, plan.files)), extra={lastdiff.EXTRA_KEY: rows}
    )


def chain_plan(server):
    return local(_plan([(MIDDLE, END, SECOND), (BASE, MIDDLE, FIRST)]), server)


def md5(data):
    return hashlib.md5(data).hexdigest()


def test_the_patches_are_fetched_ahead_not_the_whole_file(tmp_path, served):
    (tmp_path / "game").write_bytes(BASE)
    files = lastdiff.ahead(chain_plan(served), tmp_path)
    assert [f.md5 for f in files] == [md5(FIRST), md5(SECOND)]


@pytest.mark.parametrize("have", [None, b"changed by hand"])
def test_a_file_no_patch_fits_is_fetched_whole(tmp_path, served, have):
    if have is not None:
        (tmp_path / "game").write_bytes(have)
    assert [f.md5 for f in lastdiff.ahead(chain_plan(served), tmp_path)] == [md5(END)]


def test_a_file_that_does_not_change_is_not_fetched(tmp_path, served):
    (tmp_path / "game").write_bytes(END)
    assert lastdiff.ahead(chain_plan(served), tmp_path) == []


@pytest.mark.parametrize("have", [BASE, b"changed by hand"])
def test_the_update_takes_everything_from_the_cache(tmp_path, served, have):
    game, cache = tmp_path / "install", tmp_path / "cache"
    game.mkdir()
    (game / "game").write_bytes(have)
    plan = chain_plan(served)
    dd.predownload(plan, game, cache, files=lastdiff.ahead(plan, game))
    assert (game / "game").read_bytes() == have
    served.requests.clear()

    outcome = lastdiff.apply(plan, game, cache=cache)
    dd.sync(plan, game, chunk_cache=cache)

    assert (game / "game").read_bytes() == END
    assert outcome.downloaded_bytes == 0
    assert served.requests == []


def test_a_damaged_cached_patch_is_downloaded_again(tmp_path, served):
    game, cache = tmp_path / "install", tmp_path / "cache"
    game.mkdir()
    (game / "game").write_bytes(BASE)
    plan = chain_plan(served)
    dd.predownload(plan, game, cache, files=lastdiff.ahead(plan, game))
    (cache / "files" / md5(FIRST)).write_bytes(b"x" * len(FIRST))
    outcome = lastdiff.apply(plan, game, cache=cache)
    assert outcome.applied == 1 and outcome.downloaded_bytes == len(FIRST)
    assert (game / "game").read_bytes() == END


def test_a_hotfix_after_the_predownload_still_uses_its_patches(tmp_path, served):
    """1.6.2 was offered ahead and 1.6.4 went live: the fetched step is not thrown away."""
    game, cache = tmp_path / "install", tmp_path / "cache"
    game.mkdir()
    (game / "game").write_bytes(BASE)
    ahead = local(_plan([(BASE, MIDDLE, FIRST)], final=MIDDLE), served)
    dd.predownload(ahead, game, cache, files=lastdiff.ahead(ahead, game))
    direct = b"d" * (len(SECOND) + 5)  # cheaper than both steps, dearer than the one missing
    live = local(_plan([(MIDDLE, END, SECOND), (BASE, END, direct), (BASE, MIDDLE, FIRST)]), served)
    outcome = lastdiff.apply(live, game, cache=cache)
    assert outcome.applied == 1 and outcome.downloaded_bytes == len(SECOND)


# --- the backend --------------------------------------------------------------------------------
@pytest.fixture
def make(tmp_path, monkeypatch, served):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    plan = dataclasses.replace(chain_plan(served), version="1.7.0", exe=nte.EXE)
    monkeypatch.setattr(
        NteDirectBackend, "predownload_factory", staticmethod(lambda *_a, **_k: plan)
    )

    def build(**values):
        backend = NteDirectBackend(
            make_context(
                tmp_path,
                "direct-nte",
                {"install_dir": str(tmp_path / "nte"), "prefix": str(tmp_path / "pfx"), **values},
            )
        )
        monkeypatch.setattr(backend, "_launcher_running", lambda: False)
        write_exe(backend.install_dir() / nte.EXE, "MZ")
        (backend.install_dir() / "game").write_bytes(BASE)
        backend._write_version_file("1.6.4", "nte")
        backend._write_latest("1.6.4")
        return backend

    return build


def test_nte_downloads_the_next_version_ahead(make, served):
    backend = make()
    assert backend.supports_predownload
    backend._refresh_predownload_state()
    assert backend.status().data["predownload_version"] == "1.7.0"
    assert backend.status().data["predownload_ready"] is False
    backend.predownload()
    assert backend.status().data["predownload_ready"] is True
    assert sorted(served.requests) == sorted([_path(FIRST), _path(SECOND)])
    assert (backend.install_dir() / "game").read_bytes() == BASE


@pytest.mark.parametrize("own", [None, "fhd", "hd"])
def test_the_launchers_own_updates_offer_no_predownload(make, monkeypatch, own):
    backend = make(**({} if own else {"nte_updates": "launcher"}))
    if own:
        root = backend.install_dir()
        write_exe(root / own / nte.EXE, "MZ")
        (root / nte.EXE).unlink()
    monkeypatch.setattr(
        NteDirectBackend,
        "predownload_factory",
        staticmethod(lambda *_a, **_k: pytest.fail("asked")),
    )
    backend._write_predownload_state("1.7.0", False)
    backend._refresh_predownload_state()
    assert "predownload_version" not in backend.status().data
    from nadare.core.backends import BackendError

    with pytest.raises(BackendError, match="launcher"):
        backend.predownload()
