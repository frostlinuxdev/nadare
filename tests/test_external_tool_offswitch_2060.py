# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2060: the index can turn an external tool off, with a reason; Restore Japanese stays allowed.

The switch is the ``external_tools`` field of ``notices.json``. Older builds read only
``notices`` from that document, so they ignore it. Anything other than ``"enabled": false``
leaves a tool on, and an unknown tool id is ignored. When the feed cannot be fetched, the last
cached copy decides; with no cache every tool is on.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nadare.core import externalops, externalpatch, hosting, notices, paths
from nadare.core.backends import BackendError

CPDD = externalpatch.CPDD_EN
TORI = externalpatch.TORIKUSHIII_EN
URL = "https://example.org/index/notices.json"
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


def _doc(tools) -> dict:
    return {"notices": [], "external_tools": tools}


# ---- parsing --------------------------------------------------------------------------------
def test_a_tool_turned_off_is_listed_with_its_reason():
    doc = _doc({CPDD.id: {"enabled": False, "reason": "Publisher ban wave reported."}})
    assert notices.tool_switches(doc) == {CPDD.id: "Publisher ban wave reported."}


def test_enabled_true_leaves_the_tool_on():
    assert notices.tool_switches(_doc({CPDD.id: {"enabled": True, "reason": "x"}})) == {}


@pytest.mark.parametrize(
    "doc",
    [
        {"notices": []},  # missing
        _doc(None),
        _doc([CPDD.id]),  # a list, not an object
        _doc("off"),
        _doc({CPDD.id: "off"}),
        _doc({CPDD.id: {"enabled": "false"}}),  # a string is not false
        _doc({CPDD.id: {"enabled": 0}}),
        _doc({CPDD.id: {}}),
        _doc({CPDD.id: None}),
        "garbled",
        None,
        [],
    ],
)
def test_a_missing_garbled_or_wrongly_typed_field_means_enabled(doc):
    assert notices.tool_switches(doc) == {}


def test_a_turned_off_tool_without_a_reason_gets_a_plain_one():
    reason = notices.tool_switches(_doc({CPDD.id: {"enabled": False}}))[CPDD.id]
    assert reason and "turned off" in reason


def test_a_wrongly_typed_reason_still_turns_the_tool_off():
    found = notices.tool_switches(_doc({CPDD.id: {"enabled": False, "reason": ["x"]}}))
    assert CPDD.id in found


def test_the_reason_is_capped_and_plain_text():
    reason = "<b>bad</b>\x1b[31m " + "y" * 1000
    got = notices.tool_switches(_doc({CPDD.id: {"enabled": False, "reason": reason}}))[CPDD.id]
    assert len(got) <= notices.MAX_REASON
    assert "\x1b" not in got and "\n" not in got
    assert got.startswith("<b>bad</b>")  # kept as text: the GUI never reads it as markup


def test_an_unknown_tool_id_is_ignored():
    doc = _doc({"kibotl-en": {"enabled": False}, CPDD.id: {"enabled": False, "reason": "r"}})
    assert externalpatch.switched_off_in(doc) == {CPDD.id: "r"}


def test_old_builds_still_read_the_notices_of_such_a_document():
    doc = {
        "notices": [{"id": "n1", "text": "hello"}],
        "external_tools": {CPDD.id: {"enabled": False}},
    }
    assert [n.id for n in notices.parse(doc, url=URL)] == ["n1"]


# ---- the cached copy ------------------------------------------------------------------------
@pytest.fixture
def feed(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(hosting, "index_base", lambda: "https://example.org/index/")

    def publish(tools, *, failed: bool = False) -> None:
        def fetch(url, timeout):
            if failed:
                raise OSError("index down")
            return _doc(tools)

        notices.load(URL, fetch=fetch, now=1000.0 if not failed else 1000.0 + 7 * 3600)

    return publish


def test_no_cache_means_every_tool_is_on(feed):
    assert externalpatch.switched_off() == {}


def test_the_switch_is_read_from_the_cached_feed(feed):
    feed({TORI.id: {"enabled": False, "reason": "Broken release."}})
    assert externalpatch.switched_off() == {TORI.id: "Broken release."}


def test_when_the_index_cannot_be_fetched_the_last_cached_copy_applies(feed):
    feed({CPDD.id: {"enabled": False, "reason": "r"}})
    feed({}, failed=True)
    assert externalpatch.switched_off() == {CPDD.id: "r"}


def test_a_corrupt_cache_means_every_tool_is_on(feed, tmp_path):
    (tmp_path / "cache").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cache" / notices.CACHE_NAME).write_text("{not json")
    assert externalpatch.switched_off() == {}


# ---- externalops.run refuses; Restore stays allowed -----------------------------------------
class _Ctx:
    cancel = None

    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event) -> None:
        self.events.append(event)


class _Backend:
    kind = CPDD.kind

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ctx = _Ctx()
        self.ran: list = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(self, args, cwd) -> int:
        self.ran.append(args)
        (self.root / REL).write_bytes(b"english patched")
        return 0


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "game"
    folder = root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles"
    folder.mkdir(parents=True)
    (folder / "a.r").write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return _Backend(root)


def _fetchers(tmp_path):
    exe = tmp_path / "cache-exe" / "AzurPromiliaEnglish.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    release = externalpatch.Release(
        tag="patcher-v0.6.18", exe_url="https://github.com/a", sums_url="https://github.com/b"
    )
    return {"fetch_release": lambda t: release, "fetch_exe": lambda *a, **k: exe}


def test_run_refuses_a_tool_turned_off_and_says_why(backend, tmp_path, feed):
    feed({CPDD.id: {"enabled": False, "reason": "Publisher ban wave reported."}})
    with pytest.raises(BackendError, match="Publisher ban wave reported"):
        externalops.run(backend, CPDD.id, consent=True, **_fetchers(tmp_path))
    assert backend.ran == []
    assert (backend.root / REL).read_bytes() == b"japanese"


def test_run_of_another_tool_still_works(backend, tmp_path, feed):
    feed({TORI.id: {"enabled": False, "reason": "r"}})
    externalops.run(backend, CPDD.id, consent=True, **_fetchers(tmp_path))
    assert backend.ran


def test_restore_japanese_stays_allowed_while_the_tool_is_off(backend, tmp_path, feed):
    externalops.run(backend, CPDD.id, consent=True, **_fetchers(tmp_path))
    feed({CPDD.id: {"enabled": False, "reason": "r"}})
    (backend.root / REL).write_bytes(b"japanese")  # the game's own files are back
    externalops.restore(backend, CPDD.id)
    assert externalpatch.load_record(backend.root, CPDD.id) is None
    externalops.forget(backend, CPDD.id)


# ---- the Language row -----------------------------------------------------------------------
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def view():
    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:  # pragma: no cover
        pytest.skip("PyQt6 is not importable in this interpreter")
    from nadare.core.backends import Status
    from nadare.gui.game_view import GameView

    _app = QApplication.instance() or QApplication([])
    page = GameView()
    page.set_profile("azur", {"backend": "azurpromilia-jp-yostar"})
    page.set_status(Status(state="installed"))
    yield page
    page.close()
    page.deleteLater()


def _row(view, data: str) -> int:
    return view.language_combo.findData(data)


def test_a_tool_turned_off_cannot_be_picked_and_shows_the_reason(view):
    from PyQt6.QtCore import Qt

    view.set_external((CPDD, TORI), disabled={CPDD.id: "Publisher ban wave reported."})
    combo = view.language_combo
    index = _row(view, "cpdd-en:English")
    item = combo.model().item(index)
    assert not item.flags() & Qt.ItemFlag.ItemIsEnabled
    assert "Publisher ban wave reported." in combo.itemData(index, Qt.ItemDataRole.ToolTipRole)
    assert combo.currentData() != "cpdd-en:English"  # the recommended entry is not preselected
    assert "Publisher ban wave reported." in view.external_status.text()
    assert not view.external_status.isHidden()


def test_a_tool_turned_off_cannot_be_applied_even_if_chosen(view):
    view.set_external((CPDD, TORI), disabled={TORI.id: "Broken release."})
    view.language_combo.setCurrentIndex(_row(view, "torikushiii-en:English"))
    view._on_language_picked()
    assert not view.external_btn.isEnabled()
    assert "Broken release." in view.external_btn.toolTip()


def test_restore_japanese_stays_open_when_the_tool_in_the_game_is_turned_off(view):
    view.set_external((CPDD, TORI), "applied", active=TORI.id, disabled={TORI.id: "r"})
    view.language_combo.setCurrentIndex(_row(view, "ja"))
    view._on_language_picked()
    assert view.external_btn.text() == "Restore Japanese"
    assert view.external_btn.isEnabled()


def test_the_reason_is_shown_as_plain_text(view):
    from PyQt6.QtCore import Qt

    view.set_external((CPDD, TORI), disabled={CPDD.id: "<b>x</b>"})
    assert view.external_status.textFormat() == Qt.TextFormat.PlainText


def test_with_nothing_turned_off_the_row_is_as_before(view):
    view.set_external((CPDD, TORI))
    assert view.language_combo.currentData() == "cpdd-en:English"
    assert "turned off" not in view.external_status.text()


def test_off_reason_tooltip_is_escaped_2268(view):
    """Notice reason passed to combo and button tooltips must be HTML-escaped (#2268)."""
    from PyQt6.QtCore import Qt

    reason = '<img src="/etc/hosts"> & <b>bad</b>'
    view.set_external((CPDD, TORI), disabled={CPDD.id: reason})
    combo = view.language_combo
    index = _row(view, "cpdd-en:English")
    combo_tip = combo.itemData(index, Qt.ItemDataRole.ToolTipRole)
    assert "&lt;img" in combo_tip and "<img" not in combo_tip
    assert "&lt;b&gt;bad&lt;/b&gt;" in combo_tip

    combo.setCurrentIndex(index)
    view._on_language_picked()
    btn_tip = view.external_btn.toolTip()
    assert "&lt;img" in btn_tip and "<img" not in btn_tip


def test_off_reason_empty_string_sets_empty_combo_tooltip_2268(view):
    """Neighbour: an empty disabled reason does not wrap an empty <p></p> in the tooltip (#2268)."""
    from PyQt6.QtCore import Qt

    view.set_external((CPDD, TORI), disabled={CPDD.id: ""})
    combo = view.language_combo
    index = _row(view, "cpdd-en:English")
    assert combo.itemData(index, Qt.ItemDataRole.ToolTipRole) == ""
