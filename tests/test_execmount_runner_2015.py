# SPDX-License-Identifier: GPL-3.0-or-later
"""Audit 11-30 P05 F4 and P06 F6 (#2015): the noexec guard also looks at the game's runner.

Wine and Proton run from the runner folder, so a runner on a drive mounted noexec fails the same
way a game folder there does. Before, only the install folder and the prefix were checked, and
Play stopped with a cryptic Wine error instead of the message that names the drive.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from test_execmount_1861 import noexec  # noqa: F401 - the fixture

from nadare.core import execmount, paths
from nadare.core.backends import BackendError


def _runner(folder: Path) -> Path:
    (folder / "files" / "bin").mkdir(parents=True)
    (folder / "proton").write_text("#!/bin/sh\n")
    (folder / "files" / "bin" / "wine").write_text("#!/bin/sh\n")
    return folder


class _Backend:
    def __init__(self, tmp_path: Path, **profile) -> None:
        self._good = tmp_path / "good"
        self.ctx = SimpleNamespace(profile=dict(profile))

    def install_dir(self) -> Path:
        return self._good / "game"

    def prefix(self) -> Path:
        return self._good / "prefix"


@pytest.fixture
def data(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


def test_a_runner_path_on_a_noexec_drive_is_refused(noexec, data):  # noqa: F811
    runner = _runner(noexec / "runners" / "GE-Proton")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, runner=str(runner)))


def test_a_proton_runner_on_a_noexec_drive_is_refused(noexec, data):  # noqa: F811
    runner = _runner(noexec / "GE-Proton")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, proton_runner=str(runner)))


def test_a_wine_binary_on_a_noexec_drive_is_refused(noexec, data):  # noqa: F811
    wine = noexec / "wine" / "bin" / "wine"
    wine.parent.mkdir(parents=True)
    wine.write_text("#!/bin/sh\n")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, wine_binary=str(wine)))


def test_a_runner_by_name_is_judged_by_the_runners_folder(noexec, data, monkeypatch):  # noqa: F811
    # The managed runners folder itself sits on the noexec drive (a moved data folder).
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    _runner(noexec / "runners" / "GE-Proton9-20")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, runner="GE-Proton9-20"))


def test_a_runner_not_installed_yet_is_judged_by_the_runners_folder(
    noexec,  # noqa: F811
    data,
    monkeypatch,
):
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, runner="no-such-runner"))


def test_runners_on_a_normal_drive_pass(noexec, data):  # noqa: F811
    runner = _runner(data / "good" / "runners" / "GE-Proton")
    wine = data / "good" / "wine"
    execmount.guard_launch(_Backend(data, runner=str(runner), wine_binary=str(wine)))


def test_no_runner_setting_checks_nothing_more(noexec, data, monkeypatch):  # noqa: F811
    # A system Wine game never blames a noexec runners folder it does not use.
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    execmount.guard_launch(_Backend(data))


def test_a_backend_without_a_profile_is_fine(data):
    backend = SimpleNamespace(install_dir=lambda: data, prefix=lambda: data)
    execmount.guard_launch(backend)


def test_a_wine_found_on_path_checks_no_folder(noexec, data, monkeypatch):  # noqa: F811
    monkeypatch.chdir(noexec)
    execmount.guard_launch(_Backend(data, wine_binary="wine"))


@pytest.mark.parametrize("value", ["wine", "system", "none", "System"])
def test_a_system_wine_choice_never_blames_the_runners_folder(noexec, data, monkeypatch, value):  # noqa: F811
    # "wine" is not a runner name; it means the system Wine, not the managed folder (#2260).
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    execmount.guard_launch(_Backend(data, runner=value))


@pytest.mark.parametrize("value", ["", "wine", "system", "none"])
def test_proton_default_backend_checks_default_runner_on_noexec(
    noexec,  # noqa: F811
    data,
    monkeypatch,
    value,
):
    """#2266: a Proton-default backend with unset/wine/system/none launches on DEFAULT_FAMILY."""
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    with pytest.raises(BackendError, match="noexec"):
        execmount.guard_launch(_Backend(data, backend="direct-genshin", runner=value))


def test_proton_runner_wins_over_stale_runner_key(noexec, data):  # noqa: F811
    """#2266: execmount uses profile_runner_value precedence (proton_runner over runner)."""
    good = _runner(data / "good" / "runners" / "GE-Proton")
    stale = _runner(noexec / "runners" / "Old-Proton")
    execmount.guard_launch(_Backend(data, proton_runner=str(good), runner=str(stale)))


def test_proton_default_backend_with_wine_binary_ignores_noexec_runners_dir(
    noexec,  # noqa: F811
    data,
    monkeypatch,
):
    """#2266 neighbour: explicit wine_binary overrides DEFAULT_FAMILY on Proton-default backends."""
    monkeypatch.setattr(paths, "runners_dir", lambda: noexec / "runners")
    wine = data / "good" / "wine" / "bin" / "wine"
    wine.parent.mkdir(parents=True)
    wine.write_text("#!/bin/sh\n")
    execmount.guard_launch(
        _Backend(data, backend="direct-genshin", runner="wine", wine_binary=str(wine))
    )
