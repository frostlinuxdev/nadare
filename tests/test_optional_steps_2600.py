# SPDX-License-Identifier: GPL-3.0-or-later
"""#2600: a step the game can do without never stops Play."""

from __future__ import annotations

import pytest
import test_cli_launch_update_check_2282 as cli
from _backend_helpers import make_context
from test_cli_launch_update_check_2282 import _hermetic_launch_env  # noqa: F401 - fixture reuse
from test_pvlocales import ENV, Tool, setup  # noqa: F401 - fixture reuse
from test_silverpalace_launch_handoff import (  # noqa: F401 - fixture reuse
    _attempts,
    _fake_launcher,
    _lines,
    _no_env,
    backend,
    prefix,
)

from nadare import app
from nadare.backends import direct_silverpalace as direct_sp
from nadare.backends import direct_wuwa
from nadare.core import pvlocales
from nadare.core import silverpalace_launcher as spl
from nadare.core.backends import BackendError
from nadare.core.download import DownloadError


def test_wuwa_starts_without_the_fonts_when_they_cannot_be_downloaded(tmp_path, monkeypatch):
    game = direct_wuwa.WutheringWavesBackend(
        make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "p")})
    )
    monkeypatch.setattr(direct_wuwa.flatpakgl, "wow64_needed", lambda: True)

    def offline(*args, **kwargs):
        raise DownloadError("no network")

    monkeypatch.setattr(direct_wuwa.prefixfonts, "ensure_cjk_fonts", offline)
    game._ensure_fonts()


def test_a_full_locale_cache_leaves_it_to_the_runtime(setup, monkeypatch):  # noqa: F811
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pvlocales.os, "chmod", full)
    assert pvlocales.prepare(ENV, setup, run=Tool()) == {}
    assert not list((setup / pvlocales.FOLDER).glob(".new-*"))


@pytest.mark.parametrize("age, starts", [(30 * 86400, True), (60, False)])
def test_only_a_confirmed_newer_version_stops_a_shortcut_launch(
    tmp_path, monkeypatch, capsys, age, starts
):
    config, game, started = cli._setup_direct_profile(tmp_path, monkeypatch, published="1.2.0")
    game._write_latest("1.2.0")
    now = cli.wg.time.time()
    record = game._read_latest()
    monkeypatch.setattr(game, "_read_latest", lambda: {**record, "checked_at": now - age})

    def offline(*args, **kwargs):
        raise BackendError("no network")

    monkeypatch.setattr(game, "_load_manifest", offline)
    code = app.run_cli(["-c", str(config), "launch", "-p", "stub"])
    assert bool(started) is starts
    assert (code == 0) is starts


def test_the_publishers_launcher_opens_once_when_the_direct_start_is_unavailable(
    backend, monkeypatch  # noqa: F811
):
    calls = []

    def attempt():
        calls.append(backend._direct_mode)
        backend._direct_mode = "launcher"  # what _direct_argv does without a handoff
        return 0

    monkeypatch.setattr(backend, "_run_direct_launch", attempt)
    monkeypatch.setattr(backend, "_game_pids", list)
    _lines(backend, monkeypatch)
    assert backend._launch_direct() == 0
    assert calls == ["direct"]


def test_the_launcher_still_opens_when_the_switch_cannot_be_saved(
    backend, monkeypatch  # noqa: F811
):
    calls = _attempts(backend, monkeypatch, pids=[[1]] * 3, runs=0.4)
    _lines(backend, monkeypatch)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backend.ctx, "set", full)
    assert backend._launch_direct() == 0
    assert calls == ["direct", "launcher"]


def test_a_failed_binding_opens_the_launcher(backend, prefix, monkeypatch):  # noqa: F811
    _fake_launcher(prefix)
    _lines(backend, monkeypatch)

    def refuse(*args, **kwargs):
        raise spl.SilverPalaceLauncherError("cannot write the binding")

    monkeypatch.setattr(direct_sp.silverpalace_launcher, "write_binding", refuse)
    backend._direct_mode = "direct"
    with monkeypatch.context() as patch:
        patch.setattr(backend, "_launcher_argv", lambda: ["launcher"])
        assert backend._direct_argv(backend.direct_target()) == ["launcher"]
    assert backend._direct_mode == "launcher"


