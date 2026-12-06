# SPDX-License-Identifier: GPL-3.0-or-later
"""#2015 (audit 11-30 P02 F9): two archives with one name would share one ``.done`` record.

The receipt of an archive is ``.nadare-dl/<name>.done`` and its URL is checked first, so
each sync found the other archive's record and fetched both again, every time. The plan
is now refused before anything is downloaded, as a duplicate cache path already is.
"""

from __future__ import annotations

import pytest

from nadare.core import directdl as dd


def _archive(name: str, cache: str) -> dd.Archive:
    return dd.Archive(name, dd.RemoteFile(cache, f"https://example.invalid/{cache}", 10))


def _plan(*archives: dd.Archive) -> dd.Plan:
    return dd.Plan("dupname", "1.0", archives=archives)


def test_two_archives_with_one_name_are_refused_before_any_download(tmp_path, monkeypatch):
    fetched: list[str] = []
    monkeypatch.setattr(dd, "download", lambda *a, **k: fetched.append("x"), raising=False)
    plan = _plan(_archive("pack", "a.zip"), _archive("pack", "b.zip"))
    with pytest.raises(dd.DirectError, match="duplicate archive name"):
        dd.sync(plan, tmp_path, workers=2)
    assert fetched == []
    assert not (tmp_path / dd.STATE_DIR / "pack.done").exists()


def test_names_that_differ_only_in_case_still_pass():
    """They are two records on a case-sensitive folder; case clashes are P02 F1's subject."""
    dd._validate_plan(_plan(_archive("Pack", "a.zip"), _archive("pack", "b.zip")))


def test_names_that_normalise_alike_are_refused():
    with pytest.raises(dd.DirectError, match="duplicate archive name"):
        dd._validate_plan(_plan(_archive("dir/pack", "a.zip"), _archive("dir//pack", "b.zip")))


def test_distinct_names_still_pass():
    dd._validate_plan(_plan(_archive("pack0", "a.zip"), _archive("pack1", "b.zip")))
