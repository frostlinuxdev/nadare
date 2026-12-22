# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 2: the three Wine/Proton families share one prefix-command pipeline.

``WineGameBackend`` (catalog and direct games), ``WineBackend`` (Wine games, scripts) and
``CznBackend`` each built the launch environment by hand, in slightly different orders, and
had drifted: WineBackend never said a runner would upgrade the prefix (#1422), and neither it
nor CZN waited for a direct ``proton run`` to finish (Flatpak Sandbox), so the next setup step
could see Wine still running and refuse. The layers now live in :mod:`nadare.core.protoncmd`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import wine as wine_module
from nadare.backends.czn import backend as czn_backend
from nadare.backends.czn.backend import CznBackend
from nadare.backends.wine import WineBackend
from nadare.backends.winegame_parts import launching as winegame_launching
from nadare.core import protoncmd, runners, umu
from nadare.core.backends import BackendError, get


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def offline(self, rid, latest):
        raise BackendError("offline (no runner downloads in tests)")

    monkeypatch.setattr(WineBackend, "_download_runner", offline, raising=False)
    monkeypatch.setattr(CznBackend, "_download_runner", offline)
    monkeypatch.setattr(umu, "resolve", lambda *a, **k: "/usr/bin/umu-run")
    monkeypatch.setattr(umu, "note_first_runtime", lambda emit: None)
    monkeypatch.setattr(CznBackend, "_webview2_index_pins", staticmethod(lambda: set()))
    monkeypatch.setattr(CznBackend, "_webview2_index_source", staticmethod(lambda: ""))
    czn_backend._reset_process_state()
    yield
    czn_backend._reset_process_state()


def _runner(tmp_path: Path, name: str = "dwproton-11.0-20") -> Path:
    path = tmp_path / "runners" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "proton").write_text("#!/bin/sh\n")
    return path


def _wine(tmp_path, **profile):
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(_runner(tmp_path)), **profile}
    return WineBackend(make_context(tmp_path, "wine", profile))


def _winegame(tmp_path, **profile):
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(_runner(tmp_path)), **profile}
    return get("direct-wuwa")(make_context(tmp_path, "direct-wuwa", profile))


def _czn(tmp_path, **profile):
    runner = _runner(tmp_path)
    profile = {"prefix": str(tmp_path / "prefix"), "runner": str(runner), **profile}
    backend = CznBackend(make_context(tmp_path, "stove-czn", profile))
    return backend


MAKERS = {"winegame": _winegame, "wine": _wine, "czn": _czn}


@pytest.fixture
def spies(monkeypatch):
    calls: list[tuple[str, dict]] = []
    real_layer = protoncmd.layer_game_env
    real_finish = protoncmd.finish_game_env

    def layer(env, ctx, **kwargs):
        calls.append(("layer", kwargs))
        return real_layer(env, ctx, **kwargs)

    def finish(env, ctx, prefix, **kwargs):
        calls.append(("finish", kwargs))
        return real_finish(env, ctx, prefix, **kwargs)

    monkeypatch.setattr(protoncmd, "layer_game_env", layer)
    monkeypatch.setattr(protoncmd, "finish_game_env", finish)
    return calls


@pytest.mark.parametrize("family", sorted(MAKERS))
def test_every_family_builds_its_env_through_the_shared_layers(tmp_path, spies, family):
    backend = MAKERS[family](tmp_path)
    backend.info = lambda line: None
    backend._prefix_command(["game.exe"])
    assert [name for name, _ in spies] == ["layer", "finish"]
    assert spies[0][1]["kind"] == "proton"


@pytest.mark.parametrize("family", sorted(MAKERS))
def test_the_profiles_environment_beats_every_layer(tmp_path, family):
    extra = {"DXVK_HUD": "fps", "PROTON_ENABLE_WAYLAND": "0", "mesa_glthread": "false"}
    backend = MAKERS[family](tmp_path, extra_env=extra)
    backend.info = lambda line: None
    _argv, env = backend._prefix_command(["game.exe"])
    for name, value in extra.items():
        assert env[name] == value, name


@pytest.mark.parametrize("family", sorted(MAKERS))
def test_every_family_says_when_the_runner_will_upgrade_the_prefix(tmp_path, monkeypatch, family):
    noted: list[Path] = []
    monkeypatch.setattr(
        protoncmd,
        "note_prefix_upgrade",
        lambda backend, prefix, proton, **kw: noted.append(Path(proton)),
    )
    backend = MAKERS[family](tmp_path)
    backend.info = lambda line: None
    backend._prefix_command(["wineboot", "-u"])
    assert noted and noted[0].name == "dwproton-11.0-20"


@pytest.mark.parametrize("family", sorted(MAKERS))
def test_every_family_waits_for_a_direct_proton_run(tmp_path, monkeypatch, family):
    backend = MAKERS[family](tmp_path)
    backend.info = lambda line: None
    direct = [str(tmp_path / "runners" / "dwproton-11.0-20" / "proton"), "run", "wineboot"]
    monkeypatch.setattr(
        type(backend), "_prefix_command", lambda self, args, *a, **k: (direct, {"A": "1"})
    )
    waited: list[list[str]] = []
    monkeypatch.setattr(
        protoncmd, "wait_for_direct_proton", lambda argv, env, info: waited.append(list(argv))
    )
    monkeypatch.setattr(winegame_launching, "stream", lambda *a, **k: 0)
    monkeypatch.setattr(wine_module, "stream", lambda *a, **k: 0)
    monkeypatch.setattr(CznBackend, "_stream", lambda self, *a, **k: 0)
    assert backend._run_in_prefix(["wineboot"]) == 0
    assert waited == [direct]


def test_the_wait_skips_anything_but_a_direct_proton_run(tmp_path, monkeypatch):
    ran: list = []
    monkeypatch.setattr(protoncmd.subprocess, "run", lambda *a, **k: ran.append(a))
    protoncmd.wait_for_direct_proton(["umu-run", "wineboot"], {}, lambda line: None)
    protoncmd.wait_for_direct_proton(
        ["/x/proton", "run", "a"], {"PROTONPATH": "/x"}, lambda line: None
    )
    assert ran == []  # umu waits itself; no STEAM_COMPAT_DATA_PATH means nothing to wait on


def test_the_wait_runs_wineserver_on_protons_pfx(tmp_path, monkeypatch):
    proton = tmp_path / "proton-dir"
    (proton / "files" / "bin").mkdir(parents=True)
    (proton / "files" / "bin" / "wineserver").write_text("")
    ran: list = []
    monkeypatch.setattr(protoncmd.subprocess, "run", lambda argv, **k: ran.append((argv, k)))
    protoncmd.wait_for_direct_proton(
        [str(proton / "proton"), "run", "a"],
        {"PROTONPATH": str(proton), "STEAM_COMPAT_DATA_PATH": str(tmp_path / "data")},
        lambda line: None,
    )
    ((argv, kwargs),) = ran
    assert argv == [str(proton / "files" / "bin" / "wineserver"), "-w"]
    assert kwargs["env"]["WINEPREFIX"] == str(tmp_path / "data" / "pfx")


def test_czn_takes_its_default_runner_family_from_core(tmp_path, monkeypatch):
    asked: list[tuple] = []

    def family(kind, *, deck_mode=False):
        asked.append((kind, deck_mode))
        return "ge"

    monkeypatch.setattr(runners, "default_family", family)
    backend = CznBackend(make_context(tmp_path, "stove-czn", {"prefix": str(tmp_path / "p")}))
    wanted: list[str] = []
    monkeypatch.setattr(
        CznBackend, "_pinned_runner", lambda self, rid: wanted.append(rid) or tmp_path
    )
    backend.resolve_runner()
    assert asked == [("stove-czn", False)]
    assert wanted == ["ge"]


@pytest.mark.parametrize("setting", [None, "0", ""])
def test_implicit_layers_in_game_and_report(tmp_path, monkeypatch, setting):
    from nadare.core import mangohud, report

    manifests = tmp_path / "implicit_layer.d"
    manifests.mkdir()
    path = manifests / "lsfg.json"
    path.write_text(
        '{"layer":{"name":"VK_LAYER_LSFG","library_path":"absent.so",'
        '"disable_environment":{"DISABLE_LSFGVK":""}}}'
    )
    (manifests / "broken.json").write_text("{")
    (manifests / "other.json").write_text(
        '{"layers":[null, {"name":"VK_LAYER_ON","enable_environment":{"FEATURE":"1"}},'
        '{"name":"VK_LAYER_OFF","enable_environment":{"FEATURE":"2"}}]}'
    )
    monkeypatch.setattr(mangohud, "default_layer_roots", lambda environ: (manifests,))
    extra = {"FEATURE": "1"}
    if setting is not None:
        extra["DISABLE_LSFGVK"] = setting
    backend = _winegame(tmp_path, extra_env=extra)
    lines = []
    backend.info = lines.append
    _, env = backend._prefix_command(["game.exe"])
    if setting is None:
        assert env["DISABLE_LSFGVK"] == "1"
    else:
        assert "DISABLE_LSFGVK" not in env
    text = report.build_report(
        {"profiles": {"game": backend.ctx.profile}}, profile_name="game",
        run_command=lambda *a, **kw: "unavailable", logs_path=tmp_path / "logs",
    )
    for output in ("\n".join(lines), text):
        assert "VK_LAYER_ON" in output and "other.json" in output
        assert "VK_LAYER_OFF" not in output
        assert ("VK_LAYER_LSFG" in output) == (setting is not None)
        assert ("lsfg.json" in output) == (setting is not None)
