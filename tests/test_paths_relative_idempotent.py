# SPDX-License-Identifier: GPL-3.0-or-later
"""``check_relative`` returns a normal form: checking its own answer gives the same answer.

Surrounding spaces were stripped before ``normpath`` ran, so ``"a /"`` became ``"a "`` and only a
second call gave ``"a"``; a manifest could then list one file under two names.
"""

from __future__ import annotations

import pytest

from nadare.core import paths

POLICIES = [
    getattr(paths, name)
    for name in dir(paths)
    if name.isupper() and isinstance(getattr(paths, name), paths.RelativePolicy)
]


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: repr(p)[:60])
@pytest.mark.parametrize("raw", ["a /", "./ a", "a\\ ", " a/b/ ", "a/./b ", "x/y /"])
def test_check_relative_is_idempotent(policy: paths.RelativePolicy, raw: str) -> None:
    try:
        once = paths.check_relative(raw, policy)
    except paths.PathProblem:
        return
    assert paths.check_relative(once, policy) == once


def test_trailing_space_before_a_slash_is_dropped_for_manifests() -> None:
    assert paths.check_relative("a /", paths.MANIFEST_PATHS) == "a"
