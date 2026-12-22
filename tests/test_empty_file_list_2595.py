# SPDX-License-Identifier: GPL-3.0-or-later
"""#2595: a publisher list with nothing in it is refused; it would remove every file."""

from __future__ import annotations

import pytest

from nadare.core import railrepo, yostar


def test_an_empty_repository_list_is_refused():
    with pytest.raises(railrepo.RailError):
        railrepo.repositories({"cos_repo_files": "[]", "cos_access_info": "[]"})


def test_an_empty_manifest_is_refused():
    with pytest.raises(yostar.ManifestError, match="no files"):
        yostar._parse_manifest({
            "game_tag": "Arknights_EN", "version": "2.0",
            "base_url": "https://cdn.example/assets", "generated_at": "", "files": [],
        })
