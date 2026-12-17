# SPDX-License-Identifier: GPL-3.0-or-later
"""A profile's ``WINEDLLOVERRIDES`` is merged into Nadare's, not put in place of them.

Plain Wine with the OpenGL renderer makes Nadare set wined3d's builtin DLL overrides. A
game whose own setup asks for ``WINEDLLOVERRIDES=dxgi=n,b`` (OptiScaler and similar) used to
replace that whole value, so the renderer's overrides disappeared. The profile's DLLs now win
one by one and every other DLL keeps Nadare's mode.
"""

from __future__ import annotations

from _backend_helpers import make_context

from nadare.core import nativedll, process, protoncmd

#: What ``graphics.renderer_env`` sets for plain Wine with the OpenGL renderer.
WINED3D = "d3d9,d3d10core,d3d11,dxgi=b"


def _modes(value: str) -> dict[str, str]:
    """``{dll: mode}`` for one ``WINEDLLOVERRIDES`` value."""
    modes: dict[str, str] = {}
    for entry in value.split(";"):
        lhs, _sep, mode = entry.partition("=")
        for name in lhs.split(","):
            if name.strip():
                modes[name.strip().lower()] = mode
    return modes


def _wine_opengl_ctx(tmp_path, **profile):
    return make_context(tmp_path, "wine", {"renderer": "opengl", **profile})


def _layer(ctx, **kwargs) -> dict[str, str]:
    env: dict[str, str] = {}
    protoncmd.layer_game_env(
        env,
        ctx,
        kind="wine",
        runner=None,
        info=lambda line: None,
        **kwargs,
    )
    return env


# ---------------------------------------------------------------------------
# the bug: Nadare's own overrides must survive the profile's Environment
# ---------------------------------------------------------------------------
def test_wine_opengl_keeps_nadare_overrides_when_the_profile_adds_dxgi(tmp_path):
    ctx = _wine_opengl_ctx(tmp_path, extra_env={"WINEDLLOVERRIDES": "dxgi=n,b"})
    env = _layer(ctx)
    value = env["WINEDLLOVERRIDES"]
    modes = _modes(value)
    assert modes["dxgi"] == "n,b"
    for name in ("d3d9", "d3d10core", "d3d11"):
        assert modes[name] == "b", f"{name} lost Nadare's override: {value}"
    # Nadare's surviving entries come first, the profile's after them.
    assert value.index("d3d11") < value.index("dxgi")


def test_the_callers_extra_env_merges_into_both_layers_too(tmp_path):
    ctx = _wine_opengl_ctx(tmp_path, extra_env={"WINEDLLOVERRIDES": "dxgi=n,b"})
    env = _layer(ctx, extra_env={"WINEDLLOVERRIDES": "d3d9=n"})
    modes = _modes(env["WINEDLLOVERRIDES"])
    assert modes["d3d9"] == "n"  # the caller's value wins for its own DLL
    assert modes["dxgi"] == "n,b"
    assert modes["d3d11"] == "b"


# ---------------------------------------------------------------------------
# the merge rules themselves
# ---------------------------------------------------------------------------
def test_the_profile_beats_nadare_for_a_dll_both_set():
    env = {"WINEDLLOVERRIDES": WINED3D}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": "d3d11=n"})
    assert env["WINEDLLOVERRIDES"] == "d3d9,d3d10core,dxgi=b;d3d11=n"


def test_a_multi_dll_nadare_entry_is_split_around_the_profiles_dll():
    env = {"WINEDLLOVERRIDES": "d3d9,d3d11,d3d10core=b"}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": "d3d11=n,b"})
    assert env["WINEDLLOVERRIDES"] == "d3d9,d3d10core=b;d3d11=n,b"


def test_a_dll_name_matches_regardless_of_case():
    env = {"WINEDLLOVERRIDES": "d3d9=b;DXGI=b"}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": "DxGi=n,b"})
    assert env["WINEDLLOVERRIDES"] == "d3d9=b;DxGi=n,b"


def test_an_entry_without_a_mode_keeps_its_shape_when_split():
    env = {"WINEDLLOVERRIDES": "d3d9,dxgi"}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": "dxgi=n"})
    assert env["WINEDLLOVERRIDES"] == "d3d9;dxgi=n"


def test_a_profile_value_without_a_mode_merges_like_any_other():
    env = {"WINEDLLOVERRIDES": "d3d9=b;dxgi=b"}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": "dxgi"})
    assert env["WINEDLLOVERRIDES"] == "d3d9=b;dxgi"


def test_an_empty_profile_value_clears_the_overrides():
    """An explicit empty value still replaces: it asks for no overrides at all."""
    env = {"WINEDLLOVERRIDES": "d3d9,d3d11=b"}
    process.apply_extra_env(env, {"WINEDLLOVERRIDES": ""})
    assert env["WINEDLLOVERRIDES"] == ""


def test_every_other_key_still_replaces():
    env = {"DXVK_HUD": "1", "WINEDLLOVERRIDES": "d3d11=b"}
    process.apply_extra_env(env, {"DXVK_HUD": "fps", "MANGOHUD": "1"})
    assert env["DXVK_HUD"] == "fps"
    assert env["WINEDLLOVERRIDES"] == "d3d11=b"
    assert env["MANGOHUD"] == "1"


def test_reserved_keys_are_still_ignored():
    env = {"WINEPREFIX": "/prefix", "WINEDLLOVERRIDES": "d3d11=b"}
    process.apply_extra_env(
        env,
        {"WINEPREFIX": "/elsewhere", "WINEDLLOVERRIDES": "dxgi=n,b"},
        reserved=process.LAUNCH_RESERVED_ENV,
    )
    assert env["WINEPREFIX"] == "/prefix"
    assert _modes(env["WINEDLLOVERRIDES"]) == {"d3d11": "b", "dxgi": "n,b"}


def test_the_other_env_builder_merges_too(tmp_path):
    """``build_env`` (installers and helper commands) shares the same merge rule."""
    profile = {
        "prefix": str(tmp_path / "p"),
        "pass_env": ["WINEDLLOVERRIDES"],
        "extra_env": {"WINEDLLOVERRIDES": "dxgi=n,b"},
    }
    env = process.build_env(
        profile,
        base={"PATH": "/usr/bin", "WINEDLLOVERRIDES": "mscoree=n"},
    )
    assert env["WINEDLLOVERRIDES"] == "mscoree=n;dxgi=n,b"


# ---------------------------------------------------------------------------
# the shared helper
# ---------------------------------------------------------------------------
def test_the_merge_helper_is_idempotent():
    merged = nativedll.merge_player_winedlloverrides(WINED3D, "dxgi=n,b")
    assert merged == "d3d9,d3d10core,d3d11=b;dxgi=n,b"
    assert nativedll.merge_player_winedlloverrides(merged, "dxgi=n,b") == merged
