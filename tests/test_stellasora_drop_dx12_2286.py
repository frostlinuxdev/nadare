# SPDX-License-Identifier: GPL-3.0-or-later
"""#2286: Stella Sora drops DirectX 12 from its Graphics API choices.

On DirectX 12 under Proton, Stella Sora crashes as soon as an in-game web view (Vuplex 3D
WebView) draws. Stella Sora offers Automatic and DirectX 11 only; other Unity games keep
DirectX 12. Profiles with a saved ``dx12`` launch as Automatic, emit a one-time note
remembered per profile, and show Automatic in Settings.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

from _backend_helpers import make_context

from nadare.core import graphicsapi
from nadare.core.backends import BackendContext, get
from nadare.core.config import Config
from nadare.core.events import Event

EXE = Path("/games/stella/StellaSora.exe")


def _make_backend(
    tmp_path: Path,
    *,
    kind: str = "stellasora-yostar",
    name: str = "stella",
    config: Config | None = None,
    events: list[Event] | None = None,
    **profile: object,
):
    cfg = config or Config.load(tmp_path / "config.json")
    if name not in cfg.profiles:
        cfg.add_profile(
            name,
            backend=kind,
            install_dir=str(tmp_path / "game"),
            prefix=str(tmp_path / "prefix"),
        )
        for key, value in profile.items():
            cfg.profiles[name][key] = value
        cfg.save()
    emitted = events if events is not None else []
    ctx = BackendContext(
        name=name,
        profile=cfg.profiles[name],
        config=cfg,
        emit=emitted.append,
    )
    return get(kind)(ctx), cfg, emitted


def test_stellasora_choices_exclude_dx12():
    values = [value for _label, value in graphicsapi.choices("stellasora-yostar")]
    assert values == ["auto", "dx11"]
    assert graphicsapi.flags("stellasora-yostar", "dx12") is None
    assert graphicsapi.flags("stellasora-yostar", "dx11") == ("-force-d3d11",)


def test_other_unity_games_still_offer_dx12():
    for kind in ("direct-pgr", "direct-zzz", "direct-wuwa"):
        values = [value for _label, value in graphicsapi.choices(kind)]
        assert "dx12" in values, kind
    assert graphicsapi.flags("direct-pgr", "dx12") == ("-force-d3d12",)
    assert graphicsapi.flags("direct-zzz", "dx12") == ("-use-d3d12",)


def test_saved_dx12_launches_as_automatic_and_emits_note_once(tmp_path):
    baseline = get("stellasora-yostar")(
        make_context(
            tmp_path,
            "stellasora-yostar",
            {"install_dir": str(tmp_path / "game"), "prefix": str(tmp_path / "prefix")},
        )
    )._direct_argv(EXE)

    backend, cfg, events = _make_backend(tmp_path, graphics_api="dx12")
    argv = backend._direct_argv(EXE)
    assert argv == baseline
    assert "-force-d3d12" not in argv

    notes = [e for e in events if e.kind == "step" and "DirectX 12" in e.message]
    assert len(notes) == 1
    msg = notes[0].message.lower()
    assert "removed" in msg
    assert "automatic" in msg
    assert "crash" in msg

    # The stale graphics_api key itself is not silently rewritten on launch.
    reloaded = Config.load(tmp_path / "config.json")
    assert reloaded.profiles["stella"]["graphics_api"] == "dx12"

    # A second launch on the same profile (even after reloading config) does not repeat the note.
    events_again: list[Event] = []
    backend_again, _, _ = _make_backend(
        tmp_path, config=reloaded, name="stella", events=events_again
    )
    assert backend_again._direct_argv(EXE) == baseline
    assert [e for e in events_again if e.kind == "step" and "DirectX 12" in e.message] == []

    # A different Stella Sora profile with dx12 still gets the note once.
    events_other: list[Event] = []
    backend_other, _, _ = _make_backend(
        tmp_path,
        config=reloaded,
        name="stella2",
        events=events_other,
        graphics_api="dx12",
    )
    assert backend_other._direct_argv(EXE) == baseline
    assert len([e for e in events_other if e.kind == "step" and "DirectX 12" in e.message]) == 1


def test_saved_dx11_still_passes_force_d3d11_without_note(tmp_path):
    backend, _, events = _make_backend(tmp_path, graphics_api="dx11")
    argv = backend._direct_argv(EXE)
    assert "-force-d3d11" in argv
    assert "-force-d3d12" not in argv
    assert [e for e in events if e.kind == "step" and "DirectX 12" in e.message] == []


def test_settings_shows_automatic_for_saved_dx12_and_clears_on_save(tmp_path):
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("stella", backend="stellasora-yostar")
    config.profiles["stella"]["graphics_api"] = "dx12"
    config.save()

    page = SettingsPage()
    try:
        page.load(config, "stella")
        combo = page.option_widget("graphics_api")
        assert combo.currentData() == "auto"
        items = [combo.itemText(i) for i in range(combo.count())]
        assert all("not recognised" not in text for text in items)
        # Loading Settings does not rewrite user config silently.
        assert Config.load(tmp_path / "config.json").profiles["stella"]["graphics_api"] == "dx12"

        # Saving clears the stale dx12 value.
        page.save()
        saved = Config.load(tmp_path / "config.json").profiles["stella"].get("graphics_api")
        assert saved != "dx12"
        assert saved in (None, "auto")
    finally:
        page.deleteLater()
        app.processEvents()


def test_settings_keeps_unrecognised_for_non_removed_unknown_value(tmp_path):
    from PyQt6.QtWidgets import QApplication

    from nadare.gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    config = Config.load(tmp_path / "config.json")
    config.add_profile("stella", backend="stellasora-yostar")
    config.profiles["stella"]["graphics_api"] = "dx9"
    config.save()

    page = SettingsPage()
    try:
        page.load(config, "stella")
        combo = page.option_widget("graphics_api")
        assert combo.currentData() == "dx9"
        assert "not recognised" in combo.currentText()
    finally:
        page.deleteLater()
        app.processEvents()
