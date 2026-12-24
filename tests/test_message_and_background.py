# SPDX-License-Identifier: GPL-3.0-or-later
"""The message at the top of the page, and big backgrounds that follow the publisher."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PyQt6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    pytest.skip("PyQt6 is not importable", allow_module_level=True)

from nadare.backends import hoyo_art
from nadare.core import artindex, artwork
from nadare.core.backends import Status
from nadare.core.config import Config
from nadare.core.news import NewsError
from nadare.gui.main_window import MainWindow

FEED = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/09/new.webp"
NEXT = "https://fastcdn.hoyoverse.com/static-resource-v2/2027/01/20/next.webp"
PINNED = "https://cdn2.unrealengine.com/old.jpg"
HSR = {"backend": "direct-hsr", "title": "Honkai: Star Rail"}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(MainWindow, "_start", lambda *a, **kw: True)
    config = Config.load(tmp_path / "config.json")
    config.add_profile("alpha", backend="wine", title="Alpha")
    win = MainWindow(config, profile="alpha")
    win.toast.hide()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize("state", ["installed", "not_installed", "error"])
def test_a_status_the_page_shows_already_pops_nothing(window, state):
    window._on_result("alpha", "status", Status(state, message="x"))
    assert window.toast.isHidden()


def test_an_open_error_keeps_its_text_when_the_status_line_moves_on(window):
    window._say_error("Could not save the settings")
    window._note_status("Viewing Alpha")
    assert not window.toast.isHidden()
    assert window.toast.label.text() == "Could not save the settings"
    assert window.side_status.text() == "Viewing Alpha"


def test_a_message_shows_its_own_text(window):
    window._set_side_status("Removed Beta")
    assert not window.toast.isHidden()
    assert window.toast.label.text() == window.side_status.text() == "Removed Beta"


def test_a_removed_game_leaves_no_saved_status_for_a_new_one_of_that_name(window):
    window._on_result("alpha", "status", Status("installed", version="1"))
    data = window.config.profiles.pop("alpha")
    window.refresh_library()
    window.config.profiles["alpha"] = data
    window.refresh_library()
    window._library_stale = True
    window._ensure_library_cards()
    assert "alpha" not in window.library._statuses


@pytest.fixture
def art(tmp_path, monkeypatch):
    """The launcher feed, the index and the downloads, without a network."""
    root = tmp_path / "covers"
    root.mkdir()
    state = {"feed": FEED, "asked": 0, "got": [], "broken": set()}

    def fetch_art(game_id, *args, **kwargs):
        state["asked"] += 1
        if state["feed"] is None:
            raise NewsError("503")
        return {"hero": state["feed"]}

    def store(url, slug, kind, **kwargs):
        if url in state["broken"]:
            raise OSError("404")
        state["got"].append(url)
        path = root / f"{slug}-{kind}.{url.rsplit('.', 1)[1]}"
        path.write_bytes(b"x")
        artwork.src_sidecar(path).write_text(url)
        return path

    monkeypatch.setattr(artwork, "cache_dir", lambda: root)
    monkeypatch.setattr(artwork, "_schedule_cover_migration", lambda _root: None)
    monkeypatch.setattr(artwork, "_store", store)
    monkeypatch.setattr(artwork, "_launcher_art", {})
    monkeypatch.setattr(artwork, "_index_failures", {})
    monkeypatch.setattr(hoyo_art, "fetch_art", fetch_art)
    monkeypatch.setattr(
        artindex, "lookup",
        lambda backend, art="cover", wait=False: [(PINNED, ("cdn2.unrealengine.com",))],
    )
    return state


def _wide():
    path = artwork.fetch(dict(HSR), HSR["title"], "cover", art="wide")
    return None if path is None else artwork.src_sidecar(path).read_text()


def test_the_launchers_current_background_beats_the_pinned_link(art):
    assert _wide() == FEED
    assert PINNED not in art["got"]


def test_a_new_patch_replaces_the_background_and_an_unchanged_one_costs_nothing(art):
    assert _wide() == FEED
    assert _wide() == FEED
    assert art["asked"] == 1 and art["got"] == [FEED], "asked again within the hour"
    art["feed"] = NEXT
    artwork._launcher_art.clear()  # the hour is over
    assert _wide() == NEXT
    assert art["got"] == [FEED, NEXT]


def test_an_old_pinned_image_on_disk_is_replaced(art):
    art["feed"] = None
    assert _wide() == PINNED
    art["feed"] = FEED
    artwork._launcher_art.clear()
    assert _wide() == FEED
    assert len(list(artwork.cache_dir().glob("*-cover-wide.*"))) == 2  # the image and its source


@pytest.mark.parametrize("failure", ["feed", "image"])
def test_a_failure_keeps_the_launcher_image_already_on_disk(art, failure):
    assert _wide() == FEED
    artwork._launcher_art.clear()
    if failure == "feed":
        art["feed"] = None
    else:
        art["feed"] = NEXT
        art["broken"].add(NEXT)
    assert _wide() == FEED
    assert PINNED not in art["got"]


def test_the_pinned_link_answers_when_the_launcher_does_not(art):
    art["feed"] = None
    assert _wide() == PINNED


def test_games_of_other_publishers_never_ask_the_launcher_feed(art):
    assert artwork.fetch({"backend": "direct-gfl2"}, "GFL2", "cover", art="wide") is not None
    assert art["asked"] == 0


@pytest.mark.parametrize("game", ["wuwa", "pgr"])
def test_the_kuro_background_is_that_of_the_version_the_launcher_installs(game):
    """The feed with the game's files names it; the older launcher's own feed lags behind."""
    from nadare.backends import kuro_art
    from nadare.core.sources import pgr, wuwa

    index = {"wuwa": wuwa, "pgr": pgr}[game].BUNDLE_INDEX_URL
    image = f"https://{kuro_art.IMAGE_HOSTS[0]}/a/new.webp"
    asked = []

    def get(url):
        asked.append(url)
        if url == index:
            return {"config": {"functionCode": {"background": "AbC123xyz"}}}
        return {"firstFrameImage": image}

    fetch = {"wuwa": kuro_art.fetch_wuwa_art, "pgr": kuro_art.fetch_pgr_art}[game]
    assert fetch(get) == {"hero": image}
    page = index.removesuffix("index.json") + "background/AbC123xyz/en.json"
    assert asked == [index, page]


@pytest.mark.parametrize("answer", [NewsError("503"), {}, {"config": []}])
def test_the_older_kuro_feed_answers_when_the_current_one_cannot(answer):
    from nadare.backends import kuro_art
    from nadare.core.sources import wuwa

    image = f"https://{kuro_art.IMAGE_HOSTS[0]}/a/old.webp"

    def get(url):
        if url == wuwa.BUNDLE_INDEX_URL:
            if isinstance(answer, Exception):
                raise answer
            return answer
        if url.endswith("/index.json"):
            return {"functionCode": {"background": "old"}}
        return {"firstFrameImage": image}

    assert kuro_art.fetch_wuwa_art(get) == {"hero": image}


@pytest.mark.parametrize(
    "index, page",
    [
        ({}, {}),
        ([], {}),
        ({"functionCode": {"background": "../../x"}}, {}),
        ({"functionCode": {"background": "ok"}}, {"firstFrameImage": "https://evil.example/a.webp"}),
        ({"functionCode": {"background": "ok"}}, {"firstFrameImage": "http://hw-pcdownload-qcloud.aki-game.net/a.webp"}),
    ],
)
def test_a_kuro_answer_that_names_no_usable_image_is_refused(index, page):
    from nadare.backends import kuro_art

    def get(url):
        if url.endswith("/index.json"):
            return index
        assert ".." not in url
        return page

    try:
        assert kuro_art.fetch_wuwa_art(get) == {}
    except NewsError:
        pass


@pytest.mark.parametrize("kind", ["direct-wuwa", "direct-pgr", "direct-endfield"])
def test_other_publishers_games_follow_their_launcher(art, monkeypatch, kind):
    from nadare.core import backends

    cls = backends.get(kind)
    url = f"https://{cls.art_image_hosts[0]}/new.webp"
    monkeypatch.setattr(cls, "art_source", staticmethod(lambda: {"hero": url}))
    path = artwork.fetch({"backend": kind}, "G", "cover", art="wide")
    assert artwork.src_sidecar(path).read_text() == url


def test_osu_has_a_background_of_its_own(art, monkeypatch):
    monkeypatch.setattr(artindex, "lookup", lambda *a, **kw: [])
    path = artwork.fetch({"backend": "native-osu"}, "osu!", "cover", art="wide")
    assert artwork.src_sidecar(path).read_text().startswith(
        "https://raw.githubusercontent.com/ppy/osu-resources/"
    )
    assert art["asked"] == 0


ENDFIELD_IMAGE = "https://gl-utils-public.hg-cdn.com/hg-utils/a/b7.webp"


def _endfield(image):
    return {
        "proxy_rsps": [
            {"kind": "get_banner", "get_banner_rsp": {"banners": []}},
            {"kind": "get_main_bg_image", "get_main_bg_image_rsp": {"main_bg_image": image}},
        ]
    }


def test_endfields_launcher_names_its_background():
    from nadare.backends import endfield_art

    asked = []

    def post(url, body):
        asked.append((url, body))
        return _endfield({"url": ENDFIELD_IMAGE, "video_url": "https://x.example/v.mp4"})

    assert endfield_art.fetch_endfield_art(post) == {"hero": ENDFIELD_IMAGE}
    url, body = asked[0]
    assert url.startswith("https://launcher.gryphline.com/")
    assert body["proxy_reqs"][0]["kind"] == "get_main_bg_image"


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {},
        {"proxy_rsps": None},
        {"proxy_rsps": ["x", {"kind": "get_main_bg_image"}]},
        _endfield(None),
        _endfield({"url": "https://evil.example/a.webp"}),
        _endfield({"url": ENDFIELD_IMAGE.replace("https", "http")}),
    ],
)
def test_an_endfield_answer_without_a_usable_image_gives_none(answer):
    from nadare.backends import endfield_art

    assert endfield_art.fetch_endfield_art(lambda url, body: answer) == {}
