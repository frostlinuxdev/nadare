# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""A typed game or prefix folder must be a full path."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nadare.core import diskspace, fstype, prefixguard

NOT_FULL = ["Games/mine", "mine", "~no-such-user-here/mine", "file:///tmp/mine", "$HOME/mine"]


@pytest.mark.parametrize("typed", NOT_FULL)
@pytest.mark.parametrize("key", ["prefix", "install_dir"])
def test_settings_refuses_a_folder_that_is_not_a_full_path(typed, key):
    from nadare.gui.settings_parts.options import OptionsMixin
    from nadare.gui.settings_parts.persistence import PersistenceMixin

    page = SimpleNamespace(
        _config=None,
        _profile="mine",
        _option_widgets={key: SimpleNamespace(text=lambda: typed)},
        _option_value=OptionsMixin._option_value,
    )
    said = PersistenceMixin._unsafe_folder_message(page, {})
    assert "full folder path" in said
    assert "inside it" not in said
    # A value saved earlier does not block saving other settings.
    assert PersistenceMixin._unsafe_folder_message(page, {key: typed}) == ""


def test_a_home_path_is_still_a_full_path():
    assert prefixguard.unsafe_reason("~/Games/mine", as_prefix=True) == ""


def test_an_unknown_user_in_a_typed_path_does_not_raise():
    typed = "~no-such-user-here/mine"
    assert diskspace.free_bytes(typed) > 0
    diskspace.mount_point(typed)
    fstype.is_windows_format(typed)
    prefixguard.destination_problem(typed)


def test_a_runner_under_an_unknown_user_is_a_missing_runner():
    from nadare.core import runners

    typed = "~no-such-user-here/GE-Proton"
    with pytest.raises(runners.RunnerError):
        runners.resolve_runner(typed)
    assert runners.looks_like_runner(typed) is False
    assert runners.is_valve_proton(typed) is False
    assert runners.runner_source(typed) == "custom"


def test_settings_reads_a_path_under_an_unknown_user():
    from nadare.gui.settings_parts.options import OptionsMixin

    typed = "~no-such-user-here/game.exe"
    option = SimpleNamespace(key="exe", kind="path_file", label="Program")
    warnings: list[str] = []
    editor = SimpleNamespace(text=lambda: typed)
    assert OptionsMixin._read_editor(SimpleNamespace(), option, editor, warnings) == typed
    assert "does not exist" in warnings[0]
