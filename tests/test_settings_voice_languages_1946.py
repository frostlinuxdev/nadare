# SPDX-License-Identifier: GPL-3.0-or-later
"""#1946: the HoYo voice languages show as a checkable list, and an empty list is refused."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:  # pragma: no cover - only when PyQt6 is missing
    from PyQt6.QtWidgets import QApplication, QCheckBox
except Exception:  # noqa: BLE001
    pytest.skip("PyQt6 is not importable in this interpreter", allow_module_level=True)

from nadare.core.config import Config
from nadare.gui.settings import SettingsPage


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture
def page(qapp):
    widget = SettingsPage()
    yield widget
    widget.deleteLater()
    qapp.processEvents()


def _config(tmp_path, kind="direct-genshin", **profile):
    config = Config.load(tmp_path / "config.json")
    config.add_profile("sample", backend=kind, **profile)
    return config


def _boxes(page) -> dict[str, QCheckBox]:
    editor = page.option_widget("hoyo_voices")
    return {box.property("voice"): box for box in editor.findChildren(QCheckBox)}


@pytest.mark.parametrize(
    "kind", ["direct-genshin", "direct-hsr", "direct-zzz", "direct-petit-planet"]
)
def test_a_new_profile_shows_english_alone_checked(tmp_path, page, kind):
    page.load(_config(tmp_path, kind), "sample")
    boxes = _boxes(page)
    assert list(boxes) == ["zh-cn", "en-us", "ja-jp", "ko-kr"]
    assert [code for code, box in boxes.items() if box.isChecked()] == ["en-us"]


def test_a_chosen_set_is_saved_as_a_list_and_shown_again(tmp_path, page):
    config = _config(tmp_path)
    page.load(config, "sample")
    boxes = _boxes(page)
    boxes["ko-kr"].setChecked(True)
    boxes["ja-jp"].setChecked(True)
    page.save()
    assert config.profile("sample")["hoyo_voices"] == ["en-us", "ja-jp", "ko-kr"]
    page.load(config, "sample")
    assert [c for c, box in _boxes(page).items() if box.isChecked()] == ["en-us", "ja-jp", "ko-kr"]


def test_an_untouched_default_saves_nothing(tmp_path, page):
    config = _config(tmp_path)
    page.load(config, "sample")
    page.save()
    assert "hoyo_voices" not in config.profile("sample")


def test_going_back_to_english_alone_is_saved(tmp_path, page):
    """As for every option, a changed value set back to the default is written down."""
    config = _config(tmp_path, hoyo_voices=["ja-jp"])
    page.load(config, "sample")
    boxes = _boxes(page)
    boxes["ja-jp"].setChecked(False)
    boxes["en-us"].setChecked(True)
    page.save()
    assert config.profile("sample")["hoyo_voices"] == ["en-us"]


def test_no_language_checked_is_refused(tmp_path, page, monkeypatch):
    shown = []
    monkeypatch.setattr(
        "nadare.gui.settings.QMessageBox.warning",
        staticmethod(lambda parent, title, text, *a, **k: shown.append(text)),
    )
    config = _config(tmp_path, hoyo_voices=["ja-jp"])
    page.load(config, "sample")
    for box in _boxes(page).values():
        box.setChecked(False)
    page.save()
    assert shown and "voice language" in shown[0] and "not saved" in shown[0]
    assert config.profile("sample")["hoyo_voices"] == ["ja-jp"]


def test_restore_defaults_checks_english_alone(tmp_path, page):
    page.load(_config(tmp_path, hoyo_voices=["ja-jp", "ko-kr"]), "sample")
    page._restore_option_defaults()
    assert [c for c, box in _boxes(page).items() if box.isChecked()] == ["en-us"]


def test_toggling_a_voice_language_marks_the_form_unsaved(tmp_path, page):
    """#2266: MultiChoiceEditor is tracked in _form_state so edits count as unsaved."""
    page.load(_config(tmp_path), "sample")
    assert not page._has_unsaved_changes()
    _boxes(page)["ja-jp"].setChecked(True)
    assert page._has_unsaved_changes()
    _boxes(page)["ja-jp"].setChecked(False)
    assert not page._has_unsaved_changes()


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        ("ja-jp", ["ja-jp"]),
        ("ja-jp, ko-kr", ["ja-jp", "ko-kr"]),
        ("EN-US, ja-jp", ["en-us", "ja-jp"]),
        (123, []),
    ],
)
def test_saved_string_or_scalar_loads_safely(tmp_path, page, saved, expected):
    """#2266: set_values accepts a comma string (like hoyovoices.chosen) and ignores scalars."""
    page.load(_config(tmp_path, hoyo_voices=saved), "sample")
    assert [c for c, box in _boxes(page).items() if box.isChecked()] == expected


def test_saving_a_voice_edit_clears_unsaved_state(tmp_path, page):
    """#2266 neighbour: loading a list starts clean, editing marks unsaved, and save clears it."""
    config = _config(tmp_path, hoyo_voices=["ko-kr", "ja-jp"])
    page.load(config, "sample")
    assert not page._has_unsaved_changes()
    _boxes(page)["zh-cn"].setChecked(True)
    assert page._has_unsaved_changes()
    page.save()
    assert not page._has_unsaved_changes()
    assert config.profile("sample")["hoyo_voices"] == ["zh-cn", "ja-jp", "ko-kr"]
