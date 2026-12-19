# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Silver Palace: the Graphics API choice is written to the game's Engine.ini (#2440).

The publisher's launcher starts the game without an API switch, so the ``-dx11``/``-dx12``
switch only reaches the game when Nadare starts it. The game reads ``DefaultGraphicsRHI`` from
``Saved/Config/WindowsClient/Engine.ini`` on every start, from either path. Nadare changes
that one value and nothing else, and leaves the file alone whenever its shape is not the one
it knows: a file Nadare cannot read exactly is never rewritten.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.core import backends
from nadare.core.sources import silverpalace_rhi as rhi

KIND = "direct-silverpalace"
SECTION = "[/Script/WindowsTargetPlatform.WindowsTargetSettings]"


def _ini(value: str = "DefaultGraphicsRHI_DX12", *, eol: str = "\r\n", extra: str = "") -> bytes:
    lines = [
        "[Core.System]",
        "Paths=../../../Engine/Content",
        "",
        "[/Script/Engine.RendererSettings]",
        "r.Shadow.Virtual.Enable=1",
        "",
        SECTION,
        "bEnableDistanceFields=true",
        "bTarget32Bit=false",
        f"DefaultGraphicsRHI={value}",
        "D3D12TargetedShaderFormats=PCD3D_SM6",
        "D3D11TargetedShaderFormats=PCD3D_SM5",
        "",
        "[/Script/Engine.RendererSettings]",
        "r.Shadow.Virtual.Enable=1",
        "",
    ]
    return (eol.join(lines) + eol + extra).encode("utf-8")


def _game(tmp_path: Path, raw: bytes | None = None) -> tuple[Path, Path]:
    install = tmp_path / "game"
    ini = install.joinpath(*rhi.ENGINE_INI)
    ini.parent.mkdir(parents=True)
    if raw is not None:
        ini.write_bytes(raw)
    return install, ini


# ---------------------------------------------------------------- reading
def test_reads_the_value_the_game_wrote(tmp_path):
    install, _ = _game(tmp_path, _ini())
    assert rhi.read_rhi(install) == "DefaultGraphicsRHI_DX12"


def test_reads_nothing_without_the_file(tmp_path):
    install, _ = _game(tmp_path)
    assert rhi.read_rhi(install) is None


# ---------------------------------------------------------------- the one change it makes
def test_only_the_value_changes_and_crlf_is_kept(tmp_path):
    install, ini = _game(tmp_path, _ini())
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "changed" and out.found == "DefaultGraphicsRHI_DX12"
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11")


def test_lf_files_stay_lf(tmp_path):
    install, ini = _game(tmp_path, _ini(eol="\n"))
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "changed"
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11", eol="\n")


def test_a_last_line_without_a_line_end_is_kept_that_way(tmp_path):
    raw = f"{SECTION}\r\nDefaultGraphicsRHI=DefaultGraphicsRHI_DX12".encode()
    install, ini = _game(tmp_path, raw)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "changed"
    assert ini.read_bytes() == f"{SECTION}\r\nDefaultGraphicsRHI=DefaultGraphicsRHI_DX11".encode()


def test_a_utf8_bom_is_kept(tmp_path):
    install, ini = _game(tmp_path, b"\xef\xbb\xbf" + _ini())
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "changed"
    assert ini.read_bytes() == b"\xef\xbb\xbf" + _ini("DefaultGraphicsRHI_DX11")


def test_the_same_value_writes_nothing(tmp_path):
    install, ini = _game(tmp_path, _ini("DefaultGraphicsRHI_DX11"))
    before = ini.stat().st_mtime_ns
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "unchanged"
    assert ini.stat().st_mtime_ns == before


def test_the_file_mode_is_kept(tmp_path):
    install, ini = _game(tmp_path, _ini())
    ini.chmod(0o640)
    rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert ini.stat().st_mode & 0o777 == 0o640


def test_no_temporary_file_is_left_behind(tmp_path):
    install, ini = _game(tmp_path, _ini())
    rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert sorted(p.name for p in ini.parent.iterdir()) == ["Engine.ini"]


def test_only_known_values_are_written(tmp_path):
    install, ini = _game(tmp_path, _ini())
    with pytest.raises(ValueError):
        rhi.set_rhi(install, "DefaultGraphicsRHI_DX11\r\n[Evil]")
    assert ini.read_bytes() == _ini()


# ---------------------------------------------------------------- shapes it leaves alone
def _left_alone(tmp_path, raw: bytes, reason: str):
    install, ini = _game(tmp_path, raw)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped", out
    assert reason in out.reason
    assert ini.read_bytes() == raw
    assert sorted(p.name for p in ini.parent.iterdir()) == ["Engine.ini"]


def test_missing_file_is_not_created(tmp_path):
    install, ini = _game(tmp_path)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped" and "not found" in out.reason
    assert not ini.exists()


def test_unknown_value_is_left_alone(tmp_path):
    _left_alone(tmp_path, _ini("DefaultGraphicsRHI_DX13"), "unknown value")


def test_no_key_is_left_alone(tmp_path):
    raw = _ini().replace(b"DefaultGraphicsRHI=DefaultGraphicsRHI_DX12\r\n", b"")
    _left_alone(tmp_path, raw, "no DefaultGraphicsRHI")


def test_two_keys_are_left_alone(tmp_path):
    raw = _ini(extra=f"{SECTION}\r\nDefaultGraphicsRHI=DefaultGraphicsRHI_DX12\r\n")
    _left_alone(tmp_path, raw, "more than one")


def test_an_array_form_of_the_key_is_left_alone(tmp_path):
    raw = _ini(extra="[Other]\r\n+DefaultGraphicsRHI=DefaultGraphicsRHI_DX11\r\n")
    _left_alone(tmp_path, raw, "more than one")


def test_the_key_in_another_section_is_left_alone(tmp_path):
    raw = _ini().replace(SECTION.encode(), b"[/Script/Somewhere.Else]")
    _left_alone(tmp_path, raw, "section")


def test_the_section_twice_is_left_alone(tmp_path):
    raw = _ini(extra=f"{SECTION}\r\nbTarget32Bit=false\r\n")
    _left_alone(tmp_path, raw, "section")


def test_spaces_around_the_key_are_left_alone(tmp_path):
    raw = _ini().replace(b"DefaultGraphicsRHI=", b"DefaultGraphicsRHI = ")
    _left_alone(tmp_path, raw, "form")


@pytest.mark.parametrize(
    "raw",
    [b"\xff\xfe" + _ini().decode().encode("utf-16-le"), _ini() + b"\0", b"\xff\xfe\xfd" + _ini()],
)
def test_utf16_binary_or_undecodable_files_are_left_alone(tmp_path, raw):
    _left_alone(tmp_path, raw, "text")


def test_a_huge_file_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(rhi, "MAX_BYTES", 100)
    install, ini = _game(tmp_path, _ini())
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped"
    assert ini.read_bytes() == _ini()


def test_a_symlinked_file_is_left_alone(tmp_path):
    install, ini = _game(tmp_path)
    real = tmp_path / "elsewhere.ini"
    real.write_bytes(_ini())
    ini.symlink_to(real)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped"
    assert real.read_bytes() == _ini() and ini.is_symlink()


def test_a_symlinked_folder_on_the_way_is_left_alone(tmp_path):
    install = tmp_path / "game"
    real = tmp_path / "real-saved"
    real.joinpath("Config", "WindowsClient").mkdir(parents=True)
    real.joinpath("Config", "WindowsClient", "Engine.ini").write_bytes(_ini())
    (install / "SilverPalace").mkdir(parents=True)
    (install / "SilverPalace" / "Saved").symlink_to(real)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped"
    assert real.joinpath("Config", "WindowsClient", "Engine.ini").read_bytes() == _ini()


def test_a_file_changed_while_editing_is_left_alone(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    real_write = rhi._write_temp

    def racing(folder, data, mode):
        ini.write_bytes(_ini("DefaultGraphicsRHI_Default"))  # the game saved meanwhile
        return real_write(folder, data, mode)

    monkeypatch.setattr(rhi, "_write_temp", racing)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped" and "changed" in out.reason
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_Default")
    assert sorted(p.name for p in ini.parent.iterdir()) == ["Engine.ini"]


def test_a_failed_write_leaves_the_file_and_no_temporary(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    out = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert out.status == "skipped" and "disk full" in out.reason
    assert ini.read_bytes() == _ini()
    assert sorted(p.name for p in ini.parent.iterdir()) == ["Engine.ini"]


# ---------------------------------------------------------------- the backend at Play
@pytest.fixture(autouse=True)
def _idle_game(monkeypatch):
    backend = backends.get(KIND)
    monkeypatch.setattr(backend, "_game_running", lambda self: False)
    monkeypatch.setattr(backend, "_running_elsewhere", lambda self: False)


def _backend(tmp_path, **values):
    values = {"prefix": str(tmp_path / "prefix"), "install_dir": str(tmp_path / "game"), **values}
    return backends.get(KIND)(make_context(tmp_path, KIND, values))


def test_play_writes_the_chosen_api(tmp_path):
    install, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    assert rhi.read_rhi(install) == "DefaultGraphicsRHI_DX11"
    assert b.ctx.profile[rhi.RESTORE_KEY] == {
        "folder": str(install.resolve()),
        "before": "DefaultGraphicsRHI_DX12",
        "wrote": "DefaultGraphicsRHI_DX11",
    }


def test_automatic_leaves_a_file_nadare_never_changed_alone(tmp_path):
    install, ini = _game(tmp_path, _ini("DefaultGraphicsRHI_DX11"))
    b = _backend(tmp_path)
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11")


def test_back_to_automatic_restores_what_the_game_had(tmp_path):
    install, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    b.ctx.profile["graphics_api"] = "auto"
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini()
    assert b.ctx.profile.get(rhi.RESTORE_KEY) is None


def test_back_to_automatic_keeps_a_value_someone_else_set(tmp_path):
    install, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    ini.write_bytes(_ini("DefaultGraphicsRHI_Default"))  # changed in the game since
    b.ctx.profile["graphics_api"] = "auto"
    b._apply_engine_rhi()
    assert rhi.read_rhi(install) == "DefaultGraphicsRHI_Default"
    assert b.ctx.profile.get(rhi.RESTORE_KEY) is None


def test_switching_twice_keeps_the_first_original(tmp_path):
    install, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    b.ctx.profile["graphics_api"] = "dx12"
    b._apply_engine_rhi()
    assert rhi.read_rhi(install) == "DefaultGraphicsRHI_DX12"
    assert b.ctx.profile[rhi.RESTORE_KEY]["before"] == "DefaultGraphicsRHI_DX12"


def test_an_api_switch_in_launch_arguments_wins_and_the_file_is_left_alone(tmp_path):
    install, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11", launch_args="-dx12")
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini()


def test_a_skipped_file_says_why_and_never_fails_play(tmp_path):
    install, ini = _game(tmp_path, _ini("DefaultGraphicsRHI_DX13"))
    b = _backend(tmp_path, graphics_api="dx11")
    told: list[str] = []
    b.info = told.append  # type: ignore[method-assign]
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX13")
    assert any("Engine.ini" in line and "unknown value" in line for line in told)


def test_an_unexpected_error_never_fails_play(tmp_path, monkeypatch):
    _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")

    def boom(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr(rhi, "set_rhi", boom)
    b._apply_engine_rhi()  # no exception


def test_every_play_path_applies_it(tmp_path, monkeypatch):
    _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    calls: list[str] = []
    monkeypatch.setattr(b, "_apply_engine_rhi", lambda: calls.append("rhi"))
    monkeypatch.setattr(b, "_launcher_argv", lambda: ["launcher"])
    b._direct_mode = "launcher"
    assert b._direct_argv(tmp_path / "x.exe") == ["launcher"]
    assert calls == ["rhi"]


# ---------------------------------------------------------------- format changes
@pytest.mark.parametrize(
    "raw",
    [
        _ini(extra=SECTION.replace("[", "[ ") + "\n"),
        _ini(extra=SECTION.lower() + "\n"),
        _ini(extra=SECTION + " ; duplicate\n"),
        _ini().replace(b"bTarget32Bit", b"[Other] # note\nbTarget32Bit"),
        _ini().replace(b"bTarget32Bit", b"[Truncated\nbTarget32Bit"),
        _ini().replace(b"false", b"false\\"),
        _ini().replace(SECTION.encode(), b"Other=continued\\\n" + SECTION.encode()),
        _ini(eol="\r"),
        b"\xef\xbb\xbf" * 2 + _ini(),
        _ini(extra="\ufeffDefaultGraphicsRHI=other\n"),
        _ini(extra="*defaultgraphicsrhi=other\n"),
        _ini(extra="@DefaultGraphicsRHI=other\n"),
        _ini(extra="!DefaultGraphicsRHI\n"),
        _ini(extra="Binary=\x01"),
    ],
    ids=[
        "space", "case", "comment", "other", "broken", "continued-key", "continued-header",
        "cr", "two-boms", "middle-bom", "star", "at", "clear", "control",
    ],
)
def test_ambiguous_ini_is_never_edited(tmp_path, raw):
    _left_alone(tmp_path, raw, "")
    assert rhi.read_rhi(tmp_path / "game") is None


@pytest.mark.parametrize("kind", ["readonly", "owner", "hardlink"])
def test_never_replace_a_protected_file(tmp_path, monkeypatch, kind):
    install, ini = _game(tmp_path, _ini())
    if kind == "readonly":
        ini.chmod(0o444)
    elif kind == "owner":
        monkeypatch.setattr(os, "geteuid", lambda: ini.stat().st_uid + 1)
    else:
        (tmp_path / "alias").hardlink_to(ini)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini()


def test_mode_changed_while_writing_is_kept(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    write = rhi._write_temp

    def change_mode(*args):
        result = write(*args)
        ini.chmod(0o600)
        return result

    monkeypatch.setattr(rhi, "_write_temp", change_mode)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini() and ini.stat().st_mode & 0o777 == 0o600


def test_no_progress_writing_temp_aborts(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    write = os.write

    def stall(*args):
        monkeypatch.setattr(os, "write", write)  # one stall, never hang the test
        return 0

    monkeypatch.setattr(os, "write", stall)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini()
    assert list(ini.parent.iterdir()) == [ini]


def test_truncated_temp_is_not_installed(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    write = rhi._write_temp

    def truncate(*args):
        result = write(*args)
        next(ini.parent.glob(".Engine.ini.*.nadare")).write_bytes(b"partial")
        return result

    monkeypatch.setattr(rhi, "_write_temp", truncate)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini()


def test_two_editors_cannot_both_write(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    write = rhi._write_temp
    outcomes = []

    def overlap(*args):
        monkeypatch.setattr(rhi, "_write_temp", write)
        outcomes.append(rhi.set_rhi(install, "DefaultGraphicsRHI_Vulkan").status)
        return write(*args)

    monkeypatch.setattr(rhi, "_write_temp", overlap)
    outer = rhi.set_rhi(install, "DefaultGraphicsRHI_DX11")
    assert outcomes == ["skipped"] and outer.status == "changed"
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11")


# ---------------------------------------------------------------- Play and Automatic
def test_automatic_cannot_restore_in_another_install(tmp_path):
    _game(tmp_path, _ini())
    second, ini = _game(tmp_path / "other", _ini("DefaultGraphicsRHI_DX11"))
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    b.ctx.profile.update(install_dir=str(second), graphics_api="auto")
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11")


def test_repeated_play_remembers_the_games_new_choice(tmp_path):
    _, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    ini.write_bytes(_ini("DefaultGraphicsRHI_Vulkan"))
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_DX11")
    b.ctx.profile["graphics_api"] = "auto"
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_Vulkan")


def test_no_restore_credit_for_a_value_the_game_selected(tmp_path):
    _, ini = _game(tmp_path, _ini("DefaultGraphicsRHI_Vulkan"))
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    ini.write_bytes(_ini())
    b.ctx.profile["graphics_api"] = "dx12"
    b._apply_engine_rhi()
    b.ctx.profile["graphics_api"] = "auto"
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini()


def test_automatic_checks_the_value_in_the_edit_itself(tmp_path, monkeypatch):
    _, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    b.ctx.profile["graphics_api"] = "auto"
    edit = rhi.set_rhi

    def game_saved(*args, **kwargs):
        ini.write_bytes(_ini("DefaultGraphicsRHI_Default"))
        return edit(*args, **kwargs)

    monkeypatch.setattr(rhi, "set_rhi", game_saved)
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_Default")
    assert b.ctx.profile.get(rhi.RESTORE_KEY) is None


def test_failed_restore_is_reported_and_retried(tmp_path, monkeypatch):
    _, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    b._apply_engine_rhi()
    b.ctx.profile["graphics_api"] = "auto"
    told = []
    monkeypatch.setattr(b, "info", told.append)

    def full(*args):
        raise OSError("full")

    with monkeypatch.context() as m:
        m.setattr(rhi, "_write_temp", full)
        b._apply_engine_rhi()
    assert any("full" in line for line in told)
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini()


@pytest.mark.parametrize("running", ["_game_running", "_running_elsewhere"])
def test_play_does_not_edit_under_a_running_game(tmp_path, monkeypatch, running):
    _, ini = _game(tmp_path, _ini())
    b = _backend(tmp_path, graphics_api="dx11")
    monkeypatch.setattr(b, running, lambda: True)
    b._apply_engine_rhi()
    assert ini.read_bytes() == _ini()


@pytest.mark.parametrize("mode", ["direct", "launcher"])
def test_profile_program_gets_one_switch_after_the_program(tmp_path, mode):
    b = _backend(tmp_path, graphics_api="dx11", launch_exe="game.exe", launch_args="-log")
    b._direct_mode = mode
    target = b.install_dir() / "game.exe"
    assert b._direct_argv(target) == [str(target), "-dx11", "-log"]


def test_fallback_does_not_repeat_the_same_skip_notice(tmp_path, monkeypatch):
    b = _backend(tmp_path, graphics_api="dx11")
    told = []
    monkeypatch.setattr(b, "info", told.append)
    monkeypatch.setattr(b, "_launcher_argv", lambda: ["launcher"])

    def unavailable(target):
        raise OSError("unavailable")

    monkeypatch.setattr(b, "_handoff_argv", unavailable)
    b._direct_mode = "direct"
    for _ in range(2):
        assert b._direct_argv(tmp_path / "game.exe") == ["launcher"]
    assert len([line for line in told if "Engine.ini" in line]) == 1


def test_premature_eof_does_not_drop_the_tail(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    read = os.read

    def short(fd, size):
        return read(fd, size).partition(b"D3D12Targeted")[0]

    monkeypatch.setattr(os, "read", short)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini()


def test_temp_close_error_is_cleaned_up(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    close = os.close

    def fail_close(fd):
        close(fd)
        if list(ini.parent.glob(".Engine.ini.*.nadare")):
            raise OSError("delayed write error")

    monkeypatch.setattr(os, "close", fail_close)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini()
    assert list(ini.parent.iterdir()) == [ini]


def test_a_moved_parent_does_not_redirect_temp_cleanup(tmp_path, monkeypatch):
    install, ini = _game(tmp_path, _ini())
    moved = tmp_path / "moved"
    write = rhi._write_temp

    def move(*args):
        result = write(*args)
        ini.parent.rename(moved)
        ini.parent.mkdir()
        ini.write_bytes(_ini("DefaultGraphicsRHI_Default"))
        return result

    monkeypatch.setattr(rhi, "_write_temp", move)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == _ini("DefaultGraphicsRHI_Default")
    assert list(moved.iterdir()) == [moved / ini.name]
    assert (moved / ini.name).read_bytes() == _ini()


@pytest.mark.parametrize("victim", ["original", "temp"])
def test_replacement_during_the_final_read_is_detected(tmp_path, monkeypatch, victim):
    install, ini = _game(tmp_path, _ini())
    read = rhi._read
    originals = 0

    def replace_after_read(*args):
        nonlocal originals
        result = read(*args)
        if len(args) == 1:  # reading Engine.ini itself
            originals += 1
            if originals == 2:
                path = ini
                if victim == "temp":
                    path = next(ini.parent.glob(".Engine.ini.*.nadare"))
                other = tmp_path / "other.ini"
                other.write_bytes(b"x" * path.stat().st_size)
                other.replace(path)
        return result

    monkeypatch.setattr(rhi, "_read", replace_after_read)
    assert rhi.set_rhi(install, "DefaultGraphicsRHI_DX11").status == "skipped"
    assert ini.read_bytes() == (b"x" * len(_ini()) if victim == "original" else _ini())


def test_first_run_explanation_depends_on_start_method(tmp_path, monkeypatch):
    b = _backend(tmp_path, graphics_api="dx12")
    told = []
    monkeypatch.setattr(b, "info", told.append)
    monkeypatch.setattr(b, "_launcher_argv", lambda: ["launcher"])
    monkeypatch.setattr(b, "_handoff_argv", lambda target: ["helper"])
    b._direct_mode = "direct"
    assert b._direct_argv(tmp_path / "game.exe") == ["helper", "-dx12"]
    assert any("passed -dx12" in line for line in told)
    assert not any("Engine.ini" in line for line in told)
    b._direct_mode = "launcher"
    assert b._direct_argv(tmp_path / "game.exe") == ["launcher"]
    assert any("after the game's first run" in line for line in told)
