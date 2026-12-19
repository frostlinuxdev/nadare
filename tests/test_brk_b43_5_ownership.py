# SPDX-License-Identifier: GPL-3.0-or-later
import shlex

import pytest

from nadare.core import prefixguard, runtimewatch


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_full_wine_path(quote):
    path = "/mnt/雪/Frost's Games/Proton/pfx"
    watch = runtimewatch.RuntimeWatch()
    watch.feed(f"wine: {quote}{path}{quote} is not owned by you")
    assert watch.foreign_prefix == path


def test_pasteable_command(monkeypatch):
    path = "/run/user/1000/doc/Frost's Games/$(echo hello)/雪"
    monkeypatch.setattr(prefixguard.fstype, "fs_type", lambda _: "ext4")
    command = prefixguard.ownership_hint(path).splitlines()[1]
    assert shlex.split(command)[-1] == path
    assert command.endswith(shlex.quote(path))
