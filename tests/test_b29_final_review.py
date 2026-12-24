# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""b29 final review (Neon, high): the findings that a player could hit."""

from __future__ import annotations

import types
from pathlib import Path

import pytest
from _backend_helpers import make_context, write_exe

from nadare import app
from nadare.backends import azurpromilia
from nadare.backends.wine import WineBackend
from nadare.core import externalops, externalpatch, gamesandbox, patchops, sandboxed
from nadare.core.backends import BackendError
from nadare.core.config import Config

CPDD = externalpatch.CPDD_EN
TORI = externalpatch.TORIKUSHIII_EN
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"


# ---------------------------------------------------------------- 1. runner before the patcher


def _azur(tmp_path):
    return azurpromilia.AzurPromiliaBackend(make_context(tmp_path, azurpromilia.KIND))


def test_run_in_prefix_sets_up_the_runner_first(tmp_path, monkeypatch):
    """An upgrade to a new runner pin: the patcher must not run on a missing runner."""
    backend = _azur(tmp_path)
    order = []
    monkeypatch.setattr(
        backend, "_ensure_default_runner", lambda *, strict: order.append(("runner", strict))
    )
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args, **k: order.append("command") or (args, {})
    )
    monkeypatch.setattr(azurpromilia, "stream", lambda *a, **k: order.append("stream") or 0)
    monkeypatch.setattr(backend, "_wait_for_direct_proton", lambda cmd, env: None)
    backend.run_in_prefix(["x.exe"], tmp_path)
    assert order == [("runner", True), "command", "stream"]


def test_run_in_prefix_runs_nothing_when_the_runner_cannot_be_set_up(tmp_path, monkeypatch):
    backend = _azur(tmp_path)

    def fail(*, strict):
        raise BackendError("could not set up the Proton runner: offline")

    monkeypatch.setattr(backend, "_ensure_default_runner", fail)
    ran = []
    monkeypatch.setattr(azurpromilia, "stream", lambda *a, **k: ran.append(a) or 0)
    with pytest.raises(BackendError, match="Proton runner"):
        backend.run_in_prefix(["x.exe"], tmp_path)
    assert ran == []


@pytest.mark.parametrize("fails", [False, True])
def test_run_in_prefix_waits_for_wine_to_finish(tmp_path, monkeypatch, fails):
    """Direct ``proton run`` returns before Wine ends: the snapshot must come after it."""
    backend = _azur(tmp_path)
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda *, strict: None)
    monkeypatch.setattr(
        backend, "_prefix_command", lambda args, **k: (["proton", "run", *args], {"E": "1"})
    )
    waited = []
    monkeypatch.setattr(
        backend, "_wait_for_direct_proton", lambda cmd, env: waited.append((cmd, env))
    )

    def fake_stream(*a, **k):
        if fails:
            raise RuntimeError("stopped")
        return 0

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)
    if fails:
        with pytest.raises(RuntimeError):
            backend.run_in_prefix(["x.exe"], tmp_path)
    else:
        backend.run_in_prefix(["x.exe"], tmp_path)
    env = {"E": "1", "STEAM_COMPAT_INSTALL_PATH": str(tmp_path.parent)}  # #2101
    assert waited == [(["proton", "run", "x.exe"], env)]


def test_prepare_prefix_sets_up_the_runner_strictly(tmp_path, monkeypatch):
    backend = _azur(tmp_path)
    seen = []
    monkeypatch.setattr(backend, "_ensure_default_runner", lambda *, strict: seen.append(strict))
    backend.prepare_prefix()
    assert seen == [True]


class Backend:
    """Enough of a game backend for externalops, with a runner that can fail."""

    kind = CPDD.kind

    def __init__(self, root: Path, *, runner_ok: bool = True, running: bool = False) -> None:
        self.root = root
        self.ctx = types.SimpleNamespace(cancel=None, emit=None)
        self.runner_ok = runner_ok
        self.running = running
        self.order: list[str] = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def _game_running(self) -> bool:
        return self.running

    def prepare_prefix(self) -> None:
        self.order.append("prepare_prefix")
        if not self.runner_ok:
            raise BackendError("could not set up the Proton runner: offline")

    def run_in_prefix(self, args, cwd, **kw) -> int:
        self.order.append("run")
        return 0


@pytest.fixture
def game(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    return root


def _track(monkeypatch, backend):
    monkeypatch.setattr(
        externalops, "_clear_the_way", lambda *a, **k: backend.order.append("clear")
    )
    monkeypatch.setattr(
        externalops, "_remove_overlays", lambda *a, **k: backend.order.append("overlays")
    )


@pytest.mark.parametrize("tool", [CPDD, TORI], ids=lambda t: t.id)
def test_a_runner_failure_leaves_the_old_patch_alone(game, monkeypatch, tool):
    """Before: KiboTL came out, then the runner failed: the player was left in Japanese."""
    backend = Backend(game, runner_ok=False)
    _track(monkeypatch, backend)
    with pytest.raises(BackendError, match="Proton runner"):
        externalops.run(backend, tool.id, consent=True)
    assert backend.order == ["prepare_prefix"]


@pytest.mark.parametrize("tool", [CPDD, TORI], ids=lambda t: t.id)
def test_a_running_game_refuses_the_patcher_and_touches_nothing(game, monkeypatch, tool):
    backend = Backend(game, running=True)
    _track(monkeypatch, backend)
    with pytest.raises(BackendError, match="Stop the game"):
        externalops.run(backend, tool.id, consent=True)
    assert backend.order == []


def test_a_running_game_refuses_the_headless_restore(game, monkeypatch):
    backend = Backend(game, running=True)
    (game / REL).write_bytes(b"english")
    record = externalpatch.make_record(
        TORI, game, tag="v1", exe_sha256="ab" * 32, changed=[REL], game_build=None
    )
    externalpatch.save_record(game, record)
    with pytest.raises(BackendError, match="Stop the game"):
        externalops.restore(backend, TORI.id)
    assert backend.order == []
    assert externalpatch.load_record(game, TORI.id) == record


def test_restore_sets_up_the_runner_before_the_patcher(game, monkeypatch):
    backend = Backend(game, runner_ok=False)
    (game / REL).write_bytes(b"english")
    externalpatch.save_record(
        game,
        externalpatch.make_record(
            TORI, game, tag="v1", exe_sha256="ab" * 32, changed=[REL], game_build=None
        ),
    )
    fetched = []
    monkeypatch.setattr(externalops, "_fetch", lambda *a, **k: fetched.append(1))
    with pytest.raises(BackendError, match="Proton runner"):
        externalops.restore(backend, TORI.id)
    assert fetched == []


# ---------------------------------------------------------------- 2. generic wine launch_args


def test_wine_build_reads_list_text_from_an_older_settings(tmp_path):
    game = tmp_path / "game"
    exe = write_exe(game / "game.exe", "MZ")
    ctx = make_context(
        tmp_path,
        "wine",
        {
            "install_dir": str(game),
            "exe_name": "game.exe",
            "wine_binary": "/usr/bin/wine",
            "launch_args": "['-foo', 'bar baz']",
        },
    )
    argv, *_ = WineBackend(ctx).build()
    assert argv == ["/usr/bin/wine", str(exe), "-foo", "bar baz"]


# ---------------------------------------------------------------- 3. Settings in Steam Deck mode


def test_the_runner_picker_names_the_deck_runner_in_steam_deck_mode(monkeypatch):
    pytest.importorskip("PyQt6")
    from nadare.core import graphics, runners
    from nadare.gui.settings_parts.extras import discover_runners

    monkeypatch.setattr(graphics, "dxvk_ok", lambda: True)  # the host's GPU must not matter
    kind = azurpromilia.KIND
    ge = runners.pinned_tag("ge")
    dw = runners.pinned_tag(runners.default_family(kind))
    assert ge and dw and ge != dw
    label, value = discover_runners(kind, deck_mode=True)[0]
    assert value == "" and ge in label
    label, _ = discover_runners(kind)[0]
    assert dw in label


def test_without_vulkan_the_deck_label_stays_on_the_runner_that_will_run(monkeypatch):
    pytest.importorskip("PyQt6")
    from nadare.core import graphics, runners
    from nadare.gui.settings_parts.extras import discover_runners

    monkeypatch.setattr(graphics, "dxvk_ok", lambda: False)
    dw = runners.pinned_tag(runners.DEFAULT_FAMILY)
    label, _ = discover_runners(azurpromilia.KIND, deck_mode=True)[0]
    assert dw in label


# ---------------------------------------------------------------- 4. busy pill and tooltip


def test_the_patcher_shows_as_translating_not_installing():
    # Neither INSTALLING nor UPDATING: next to another game's update, UPDATING read as that
    # game's progress on this page (#2065).
    pytest.importorskip("PyQt6")
    from nadare.gui.game_view_parts.busy import _BUSY_STATES

    assert _BUSY_STATES["run_external_tool"] == "translating"
    assert _BUSY_STATES["restore_external_tool"] == "restoring"


def test_the_disabled_button_does_not_call_a_patcher_a_check():
    pytest.importorskip("PyQt6")
    from nadare.gui.main_window_parts.operations import uncancellable_tip

    assert "check" not in uncancellable_tip("run_external_tool")
    assert "check" not in uncancellable_tip("restore_external_tool")
    assert "check" in uncancellable_tip("verify")


# ---------------------------------------------------------------- 5. the patcher's Sandbox


def test_a_forced_patcher_sandbox_does_not_say_turn_the_sandbox_off():
    text = sandboxed._broad_message(ValueError("/home/x"), subject="patcher", forced=True)
    assert "turn Sandbox off" not in text
    assert "from the patcher" in text and "Move the game into a library" in text
    assert "turn Sandbox off" in sandboxed._broad_message(ValueError("/home/x"))
    # An installer follows the game's switch: turning it off still helps there.
    assert "turn Sandbox off" in sandboxed._broad_message(ValueError("/x"), subject="installer")


# ---------------------------------------------------------------- 6. a record with no files


def test_a_record_with_no_files_is_no_record(tmp_path):
    root = tmp_path / "game"
    root.mkdir()
    record = externalpatch.ExternalRecord(
        tool_id=CPDD.id, tag="v1", exe_sha256="ab" * 32, game_build=None, files={}
    )
    externalpatch.save_record(root, record)
    assert externalpatch.load_record(root, CPDD.id) is None


# ---------------------------------------------------------------- 7. CLI update and repair


class UpdatingBackend:
    kind = CPDD.kind

    def __init__(self) -> None:
        self.done: list[str] = []

    def update(self) -> None:
        self.done.append("update")

    def repair(self) -> None:
        self.done.append("repair")

    def requires_notice_ack(self) -> bool:
        return False


@pytest.mark.parametrize("command", ["update", "repair"])
def test_cli_update_and_repair_say_when_a_patch_was_undone(tmp_path, monkeypatch, command):
    backend = UpdatingBackend()
    path = tmp_path / "config.json"
    config = Config.load(path)
    config.add_profile("azur", backend="wine", title="Azur")
    config.save()
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    monkeypatch.setattr(
        app.operation_policy,
        "preflight",
        lambda *a, **k: __import__("contextlib").nullcontext(),
    )
    warned = []
    monkeypatch.setattr(patchops, "warn_if_undone", lambda be: warned.append("overlay"))
    monkeypatch.setattr(externalops, "warn_if_changed", lambda be: warned.append("external"))
    assert app.run_cli(["-c", str(path), command, "-p", "azur"]) == 0
    assert backend.done == [command]
    assert warned == ["overlay", "external"]


# ---------------------------------------------------------------- 8. one "done" line


def test_cli_external_run_leaves_the_done_line_to_externalops(tmp_path, monkeypatch, capsys):
    """externalops says how the run ended; the CLI printed a second, sometimes wrong, line."""
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"english")
    backend = types.SimpleNamespace(kind=TORI.kind, install_dir=lambda: root, info=print)
    path = tmp_path / "config.json"
    config = Config.load(path)
    config.add_profile("azur", backend="wine", title="Azur")
    config.save()
    monkeypatch.setattr(app, "create_backend", lambda *a, **k: backend)
    record = externalpatch.make_record(
        TORI, root, tag="v1", exe_sha256="ab" * 32, changed=[REL], game_build=None
    )
    externalpatch.save_record(root, record)
    monkeypatch.setattr(externalops, "run", lambda *a, **k: record)
    argv = ["-c", str(path), "patch", "external-run", "--id", TORI.id, "--yes", "-p", "azur"]
    assert app.run_cli(argv) == 0
    out = capsys.readouterr()
    text = out.out + out.err
    assert "closed without changes" not in text
    assert "changed 1 game files" not in text


# ---------------------------------------------------------------- 9. switch-over tooltip


def test_switching_from_torikushiii_to_cpdd_says_japanese_comes_back_first():
    from nadare.gui.game_view_parts.switches import SwitchesMixin

    page = types.SimpleNamespace(
        _patch_applied=False,
        _external_state="applied",
        _external_tools=(CPDD, TORI),
        _in_place_tool=lambda: TORI,
    )
    _text, enabled, tip = SwitchesMixin._language_action(page, f"{CPDD.id}:en")
    assert enabled
    assert "Nadare first puts the Japanese text back from torikushiii" in tip


# ---------------------------------------------------------------- wiring (Neon, #2061 review)


def _broad(*_a, **_k):
    raise gamesandbox.BroadBindError("/home/x")


@pytest.mark.parametrize("flatpak", [False, True])
def test_a_forced_patcher_wrap_passes_forced_to_the_broad_message(tmp_path, monkeypatch, flatpak):
    """Both raise sites in _secure_wrap, not only _broad_message itself."""
    backend = _azur(tmp_path)
    monkeypatch.setattr(sandboxed.sandbox, "in_flatpak", lambda: flatpak)
    monkeypatch.setattr(gamesandbox, "_flatpak_spawn", lambda: "/usr/bin/flatpak-spawn")
    monkeypatch.setattr(gamesandbox, "locate", lambda **_: gamesandbox.Located(binary="/x/bwrap"))
    monkeypatch.setattr(gamesandbox, "wrap", _broad)
    monkeypatch.setattr(gamesandbox, "wrap_flatpak", _broad)
    with pytest.raises(BackendError) as err:
        backend._secure_wrap(["wine", "x.exe"], {}, subject="patcher", force=True, links=False)
    assert "Move the game into a library" in str(err.value)
    assert "turn Sandbox off" not in str(err.value)


def test_the_settings_picker_asks_for_the_deck_runner_when_deck_mode_applies(monkeypatch):
    pytest.importorskip("PyQt6")
    from nadare.gui.settings_parts import extras

    asked = []
    monkeypatch.setattr(extras.steamdeck, "applies", lambda data, kind: True)
    monkeypatch.setattr(
        extras, "discover_runners", lambda kind, **kw: asked.append(kw) or [("D", "")]
    )

    class _Combo:
        def clear(self): ...
        def addItem(self, *_a): ...
        def insertItem(self, *_a): ...
        def findData(self, _v):
            return 0

        def setCurrentIndex(self, _i): ...
        def lineEdit(self): ...  # noqa: N802

    fake = types.SimpleNamespace(
        runner=_Combo(), _config=types.SimpleNamespace(data={}), _backend_kind=azurpromilia.KIND
    )
    extras.ExtrasMixin._reload_runners(fake, "")
    assert asked and asked[0].get("deck_mode") is True
