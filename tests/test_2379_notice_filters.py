# SPDX-License-Identifier: GPL-3.0-or-later
"""#2379 part 3: notice filters ``above`` and ``packaging``, and the ``requires`` marker.

Old builds ignore fields they do not know, so a narrowing filter alone would show the notice
to everyone on an old build. ``requires`` names the filters a notice needs; a build that does
not support one of them drops the notice instead.
"""

from __future__ import annotations

import pytest

from nadare.core import notices, sandbox

URL = "https://idx.example/index/notices.json"


def _one(**over):
    raw = {"id": "n1", "text": "Flatpak users: press Install on the banner.", "severity": "warn"}
    raw.update(over)
    found = notices.parse({"notices": [raw]}, url=URL)
    return found[0] if found else None


# ------------------------------------------------------------------ above
def test_above_targets_this_version_and_newer():
    item = _one(above="0.1.0b34", requires=["above"])
    assert item.above == "0.1.0b34"
    assert not notices.applies(item, "0.1.0b33", (), packaging="flatpak")
    assert notices.applies(item, "0.1.0b34", (), packaging="flatpak")
    assert notices.applies(item, "0.2.0", (), packaging="flatpak")


def test_above_and_below_make_a_range():
    item = _one(above="0.1.0b34", below="0.1.0b35", requires=["above"])
    assert notices.applies(item, "0.1.0b34", (), packaging="")
    assert not notices.applies(item, "0.1.0b35", (), packaging="")
    assert not notices.applies(item, "0.1.0b33", (), packaging="")


def test_an_unparseable_running_version_never_matches_above():
    item = _one(above="0.1.0", requires=["above"])
    assert not notices.applies(item, "weird", (), packaging="")


@pytest.mark.parametrize("bad", ["not a version", 3, ["0.1"]])
def test_a_bad_above_drops_the_notice(bad):
    assert _one(above=bad) is None


# ------------------------------------------------------------------ packaging
def test_packaging_targets_only_that_package():
    item = _one(packaging=["flatpak"], requires=["packaging"])
    assert item.packaging == ("flatpak",)
    assert notices.applies(item, "0.1.0", (), packaging="flatpak")
    assert not notices.applies(item, "0.1.0", (), packaging="appimage")
    assert not notices.applies(item, "0.1.0", (), packaging="")  # from source / pip
    both = _one(packaging=["flatpak", "appimage"], requires=["packaging"])
    assert notices.applies(both, "0.1.0", (), packaging="appimage")


@pytest.mark.parametrize("bad", ["flatpak", ["snap"], [1], ["flatpak"] * 30])
def test_a_bad_packaging_drops_the_notice(bad):
    assert _one(packaging=bad) is None


def test_the_running_package_is_known(monkeypatch):
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    monkeypatch.setenv("APPIMAGE", "/home/u/Nadare.AppImage")
    assert notices.running_packaging() == "flatpak"
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    assert notices.running_packaging() == "appimage"
    monkeypatch.delenv("APPIMAGE")
    assert notices.running_packaging() == ""


def test_applies_reads_the_running_package_by_default(monkeypatch):
    item = _one(packaging=["flatpak"], requires=["packaging"])
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: True)
    assert notices.applies(item, "0.1.0", ())
    assert notices.pick([item], "0.1.0", (), dismissed=[]) == item
    monkeypatch.setattr(sandbox, "in_flatpak", lambda: False)
    assert not notices.applies(item, "0.1.0", ())
    assert notices.pick([item], "0.1.0", (), dismissed=[]) is None


# ------------------------------------------------------------------ requires
def test_requires_with_supported_filters_keeps_the_notice():
    item = _one(above="0.1.0", packaging=["flatpak"], requires=["above", "packaging"])
    assert item is not None


def test_requires_naming_an_unsupported_filter_drops_the_notice():
    """A build that does not know a filter skips the notice instead of showing it to all."""
    assert _one(requires=["above", "gpu"]) is None
    assert _one(requires=["gpu"]) is None


@pytest.mark.parametrize("bad", ["above", [3], ["x"] * 30])
def test_a_bad_requires_drops_the_notice(bad):
    assert _one(requires=bad) is None


def test_the_supported_filters_are_the_ones_this_build_applies():
    assert set(notices.SUPPORTED_FILTERS) == {
        "below", "kinds", "above", "packaging", "fixed_in", "until"
    }


def test_a_notice_without_new_fields_still_applies_to_everyone():
    item = _one()
    assert item.above is None and item.packaging == ()
    assert notices.applies(item, "0.9.9", (), packaging="")
