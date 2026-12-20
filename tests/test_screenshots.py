# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-game screenshot key and folder: key names, journal, launch hook, desktop binders."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import ast
import json
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest

from nadare.core import launchgate, screenshotkeys, screenshots
from nadare.core.screenshots import Combo, parse

# ---- keys ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "gnome", "sway", "hypr", "x11"),
    [
        ("Print", "Print", "Print", "", 0),
        ("Ctrl+Shift+F12", "<Control><Shift>F12", "Ctrl+Shift+F12", "CTRL SHIFT", 5),
        ("Meta+Shift+PgUp", "<Shift><Super>Page_Up", "Shift+Mod4+Page_Up", "SHIFT SUPER", 65),
        ("Alt+S", "<Alt>s", "Mod1+s", "ALT", 8),
    ],
)
def test_a_key_converts_to_every_desktop(text, gnome, sway, hypr, x11):
    combo = parse(text)
    assert combo is not None
    assert (combo.gnome(), combo.sway(), combo.hyprland_mods(), combo.x11_modmask()) == (
        gnome,
        sway,
        hypr,
        x11,
    )
    assert parse(combo.portable()) == combo


@pytest.mark.parametrize(
    ("text", "keysym", "gnome"),
    [
        ("`", "grave", "grave"),
        ("A", "a", "a"),
        ("Esc", "Escape", "Escape"),
        ("Ctrl++", "plus", "<Control>plus"),
        ("Shift+~", "asciitilde", "<Shift>asciitilde"),
        ("Num+5", "KP_5", "KP_5"),
        ("Alt+Ж", "U0436", "<Alt>U0436"),
        ("F30", "F30", "F30"),
    ],
)
def test_any_single_key_is_accepted(text, keysym, gnome):
    combo = parse(text)
    assert combo is not None and screenshots.problem(text) == ""
    assert (combo.keysym, combo.gnome()) == (keysym, gnome)
    assert parse(combo.portable()) == combo


def test_a_key_only_qt_knows_has_no_keysym():
    combo = parse("Media Play")
    assert combo is not None and combo.keysym is None


@pytest.mark.parametrize("text", ["Ctrl+K, Ctrl+S", "Ctrl+Ctrl+A", "Hyper+A"])
def test_invalid_keys_are_refused_with_a_reason(text):
    assert parse(text) is None
    assert screenshots.problem(text)


def test_an_empty_key_is_off_not_a_problem():
    assert parse("") is None and screenshots.problem("") == ""


def test_settings_need_both_key_and_folder():
    assert screenshots.settings_of("g", {"screenshot_key": "Print"}) is None
    assert screenshots.settings_of("g", {"screenshot_dir": "/tmp"}) is None
    chosen = screenshots.settings_of("g", {"screenshot_key": "Print", "screenshot_dir": "/s"})
    assert chosen is not None and chosen.title == "g" and str(chosen.folder) == "/s"


def test_file_names_are_safe_and_never_overwrite(tmp_path):
    now = datetime(2026, 12, 16, 9, 5, 1)
    first = screenshots.file_path(tmp_path, "Fate/Grand Order: JP", now)
    assert first.name == "Fate_Grand_Order_JP_2026_12_16_09_05_01.png"
    first.write_bytes(b"")
    assert screenshots.file_path(tmp_path, "Fate/Grand Order: JP", now).name.endswith("_01_2.png")


# ---- desktop -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"XDG_CURRENT_DESKTOP": "KDE", "WAYLAND_DISPLAY": "wayland-0"}, "kde"),
        ({"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}, "gnome"),
        ({"SWAYSOCK": "/run/sway.sock"}, "sway"),
        ({"HYPRLAND_INSTANCE_SIGNATURE": "x", "XDG_CURRENT_DESKTOP": "Hyprland"}, "hyprland"),
        ({"XDG_CURRENT_DESKTOP": "X-Cinnamon", "DISPLAY": ":0"}, "x11"),
        ({"XDG_CURRENT_DESKTOP": "gamescope", "DISPLAY": ":1"}, ""),
        ({}, ""),
    ],
)
def test_desktop_detection(env, expected):
    assert screenshots.desktop(env) == expected


# ---- journal and hook ----------------------------------------------------------------------


def test_journal_keeps_entries_until_forgotten_newest_first():
    first = screenshots.record({"desktop": "gnome", "op": "a"})
    screenshots.record({"desktop": "gnome", "op": "b"})
    assert [e["op"] for e in screenshots.pending()] == ["b", "a"]
    screenshots.forget(first)
    assert [e["op"] for e in screenshots.pending()] == ["b"]
    screenshots.forget(screenshots.pending()[0]["id"])
    assert not screenshots.journal_path().exists()


_OTHER_NADARE = """
import sys
from nadare.core import screenshots
screenshots.record({"desktop": "kde", "op": "own", "component": "nadare", "action": "live"})
print("bound", flush=True)
sys.stdin.read()
"""


def test_another_running_nadares_keys_are_not_leftovers():
    import sys

    other = subprocess.Popen(
        [sys.executable, "-c", _OTHER_NADARE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    try:
        assert other.stdout.readline().strip() == "bound"
        screenshots.record({"desktop": "kde", "op": "own", "component": "nadare", "action": "x"})
        assert [e["action"] for e in screenshots.pending()] == ["x"]
        assert len(json.loads(screenshots.journal_path().read_text())) == 2
    finally:
        other.stdin.close()
        other.wait(10)
    assert "live" in [e["action"] for e in screenshots.pending()]
    own = screenshots._owner_id()
    assert [p.name for p in screenshots._owners_dir().iterdir() if p.name != own] == []


def _backend(profile):
    return SimpleNamespace(ctx=SimpleNamespace(name="game", profile=profile, config=None))


@pytest.fixture
def provider():
    calls = []

    def provide(settings):
        calls.append(("bind", settings))
        return screenshots.Handle(lambda: calls.append(("release", settings.profile)))

    screenshots.register(provide)
    yield calls
    screenshots.unregister(provide)


def test_hold_binds_only_a_configured_game(provider):
    screenshots.hold(_backend({"title": "Game"})).release()
    assert provider == []
    handle = screenshots.hold(
        _backend({"title": "Game", "screenshot_key": "F12", "screenshot_dir": "/s"})
    )
    handle.release()
    handle.release()
    assert [c[0] for c in provider] == ["bind", "release"]
    assert provider[0][1].combo == Combo(frozenset(), "F12")


def test_launchgate_releases_the_key_when_the_game_ends(provider, monkeypatch):
    monkeypatch.setattr(launchgate, "check", lambda backend, ignore_hold=False: None)
    backend = _backend({"screenshot_key": "Print", "screenshot_dir": "/s"})

    def launch():
        assert [c[0] for c in provider] == ["bind"]
        raise RuntimeError("the game crashed")

    backend.launch = launch
    with pytest.raises(RuntimeError):
        launchgate.play(backend)
    assert [c[0] for c in provider] == ["bind", "release"]


def test_a_failing_release_never_breaks_the_end_of_a_game():
    screenshots.Handle(lambda: 1 / 0).release()


# ---- Sway ----------------------------------------------------------------------------------


def test_sway_config_bindings_expand_variables_and_skip_modes():
    config = (
        "set $mod Mod4\n"
        'bindsym $mod+Shift+Print exec grim -g "$(slurp)" -- out.png\n'
        'mode "resize" {\n    bindsym Print exec nope\n}\n'
        "bindsym --release Print exec grim\n"
    )
    assert screenshotkeys.sway_bindings(config) == [
        ("Mod4+Shift+Print", [], 'exec grim -g "$(slurp)" -- out.png'),
        ("Print", ["--release"], "exec grim"),
    ]


# ---- GNOME ---------------------------------------------------------------------------------


class _FakeGsettings:
    def __init__(self, values):
        self.values = dict(values)

    def __call__(self, argv, forward=()):
        assert argv[0] == "gsettings"
        verb, schema, *rest = argv[1:]
        out, code = "", 0
        if verb == "get":
            out = self.values.get((schema, rest[0]), "")
            code = 0 if (schema, rest[0]) in self.values else 1
        elif verb == "set":
            self.values[(schema, rest[0])] = rest[1]
        elif verb == "reset":
            self.values.pop((schema, rest[0]), None)
        elif verb == "list-recursively":
            out = "\n".join(f"{s} {k} {v}" for (s, k), v in self.values.items() if s == schema)
        return subprocess.CompletedProcess(argv, code, out, "")


MEDIA = "org.gnome.settings-daemon.plugins.media-keys"
SHELL = "org.gnome.shell.keybindings"


def test_gnome_takes_the_key_and_gives_everything_back(monkeypatch):
    original = {
        (MEDIA, "custom-keybindings"): "@as []",
        (SHELL, "show-screenshot-ui"): "['Print']",
        (SHELL, "screenshot"): "['<Shift>Print']",
    }
    fake = _FakeGsettings(original)
    monkeypatch.setattr(screenshotkeys, "_run", fake)
    binder = screenshotkeys.GnomeBinder()
    binder.bind(parse("Print"), "game", "gdbus call ...")

    assert fake.values[(SHELL, "show-screenshot-ui")] == "@as []"
    assert fake.values[(SHELL, "screenshot")] == "['<Shift>Print']", "only the same combo"
    (path,) = ast.literal_eval(fake.values[(MEDIA, "custom-keybindings")])
    relocatable = f"{MEDIA}.custom-keybinding:{path}"
    assert fake.values[(relocatable, "binding")] == "'Print'"
    assert fake.values[(relocatable, "command")] == "'gdbus call ...'"

    binder.unbind()
    assert fake.values == original
    assert screenshots.pending() == []


def test_recovery_undoes_only_this_desktops_changes(monkeypatch):
    fake = _FakeGsettings({(SHELL, "show-screenshot-ui"): "@as []"})
    monkeypatch.setattr(screenshotkeys, "_run", fake)
    screenshots.record(
        {
            "desktop": "gnome",
            "op": "set",
            "schema": SHELL,
            "key": "show-screenshot-ui",
            "value": "['Print']",
        }  # fmt: skip
    )
    screenshots.record({"desktop": "kde", "op": "own", "component": "nadare", "action": "x"})
    assert screenshotkeys.undo_pending("gnome") == 1
    assert fake.values[(SHELL, "show-screenshot-ui")] == "['Print']"
    assert [e["desktop"] for e in screenshots.pending()] == ["kde"]


# ---- Hyprland ------------------------------------------------------------------------------


def test_hyprland_rebinds_what_it_replaced(monkeypatch):
    calls = []
    binds = [
        {"modmask": 0, "key": "Print", "dispatcher": "exec", "arg": "grimblast copy area",
         "submap": "", "locked": True},
        {"modmask": 64, "key": "Print", "dispatcher": "exec", "arg": "other", "submap": ""},
    ]  # fmt: skip

    def fake(argv, forward=()):
        calls.append(argv[1:])
        out = json.dumps(binds) if argv[1:3] == ["-j", "binds"] else "ok"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(screenshotkeys, "_run", fake)
    binder = screenshotkeys.HyprlandBinder()
    binder.bind(parse("Print"), "game", "gdbus call x")
    assert calls[1:] == [
        ["keyword", "unbind", ",Print"],
        ["keyword", "bind", ",Print,exec,gdbus call x"],
    ]
    calls.clear()
    binder.unbind()
    assert calls == [
        ["keyword", "unbind", ",Print"],
        ["keyword", "bindl", ",Print,exec,grimblast copy area"],
    ]
    assert screenshots.pending() == []


# ---- settings page -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


def _page(qapp, monkeypatch, tmp_path, **profile):
    from _parts_patch import patch_everywhere

    from nadare.core.config import Config
    from nadare.gui import settings as settings_mod

    patch_everywhere(monkeypatch, settings_mod, "create_backend",
        lambda profile, config: SimpleNamespace(
            status=lambda: SimpleNamespace(state="not_installed")
        ),
    )  # fmt: skip
    config = Config.load(tmp_path / "config.json")
    config.add_profile("sample", backend="wine", **profile)
    page = settings_mod.SettingsPage()
    page.load(config, "sample")
    return page, config


def test_settings_page_loads_and_saves_the_screenshot_section(qapp, monkeypatch, tmp_path):
    from PyQt6.QtGui import QKeySequence

    page, config = _page(qapp, monkeypatch, tmp_path, screenshot_key="Ctrl+F12")
    try:
        assert page._screenshot_key_text() == "Ctrl+F12"
        errors = []
        monkeypatch.setattr(
            "nadare.gui.settings_parts.persistence.QMessageBox.critical",
            lambda *args: errors.append(args[2]),
        )
        page.save()
        assert errors and "folder" in errors[0]
        errors.clear()
        page.screenshot_dir.setText(str(tmp_path))
        page.screenshot_key.setKeySequence(QKeySequence("Print"))
        page.save()
        assert errors == []
        stored = config.profile("sample")
        assert (stored["screenshot_key"], stored["screenshot_dir"]) == ("Print", str(tmp_path))
        assert "screenshot_format" not in stored, "JPEG is the default and not stored"
        page.screenshot_format.setCurrentIndex(page.screenshot_format.findData("png"))
        page.save()
        assert config.profile("sample")["screenshot_format"] == "png"
        page.load(config, "sample")
        assert page.screenshot_format.currentData() == "png"
        page.screenshot_key.clear()
        page.screenshot_dir.clear()
        page.screenshot_format.setCurrentIndex(0)
        page.save()
        assert "screenshot_key" not in config.profile("sample")
    finally:
        page.deleteLater()
        qapp.processEvents()


# ---- format and capture --------------------------------------------------------------------


def test_format_defaults_to_jpeg_and_names_the_extension():
    base = {"screenshot_key": "Print", "screenshot_dir": "/s"}
    assert screenshots.settings_of("g", base).extension == "jpg"
    png = screenshots.settings_of("g", {**base, "screenshot_format": "png"})
    assert (png.format, png.extension) == ("png", "png")
    odd = screenshots.settings_of("g", {**base, "screenshot_format": "bmp"})
    assert odd.format == "jpeg"


@pytest.mark.parametrize(("chosen", "magic"), [("jpeg", b"\xff\xd8"), ("png", b"\x89PNG")])
def test_capture_thread_saves_the_active_x11_window(qapp, tmp_path, monkeypatch, chosen, magic):
    from nadare.core import x11capture
    from nadare.gui import screenshots as gui

    pixels = bytes([0x20, 0x40, 0x80, 0xFF]) * (64 * 64)
    monkeypatch.setattr(
        x11capture, "capture_active_window", lambda: x11capture.Frame(64, 64, 256, pixels)
    )
    fallback = []
    capturer = gui._Capturer(fallback.append)
    folder = tmp_path / "shots"
    folder.mkdir()
    settings = screenshots.Settings("g", "My Game", parse("Print"), folder, chosen)
    for _ in range(3):
        capturer.submit(settings)
    capturer.stop()
    files = sorted(folder.iterdir())
    assert len(files) == 3 and fallback == []
    assert all(f.read_bytes().startswith(magic) for f in files)
    assert {f.suffix for f in files} == {"." + settings.extension}


def test_capture_thread_hands_a_non_x11_window_to_the_portal(qapp, tmp_path, monkeypatch):
    from nadare.core import x11capture
    from nadare.gui import screenshots as gui

    monkeypatch.setattr(x11capture, "capture_active_window", lambda: None)
    fallback = []
    capturer = gui._Capturer(fallback.append)
    folder = tmp_path / "shots"
    folder.mkdir()
    settings = screenshots.Settings("g", "Game", parse("Print"), folder)
    capturer.submit(settings)
    capturer.stop()
    assert fallback == [settings] and list(folder.iterdir()) == []


# ---- nadare launch -------------------------------------------------------------------------


@pytest.fixture
def service(qapp, monkeypatch):
    from nadare.gui import screenshots as gui

    monkeypatch.setattr(gui, "_service", None)
    bound = []
    monkeypatch.setattr(
        gui.ScreenshotService, "_bind", lambda self, session: bound.append(session.settings.profile)
    )
    yield gui, bound
    if gui._service is not None:
        gui._service.shutdown()


def test_a_launch_serves_its_key_on_the_main_thread_while_the_game_runs(service, monkeypatch):
    import threading

    gui, bound = service
    monkeypatch.setattr(launchgate, "check", lambda backend, ignore_hold=False: None)
    backend = _backend({"screenshot_key": "Print", "screenshot_dir": "/s"})
    seen = {}

    def launch():
        seen["thread"] = threading.current_thread() is threading.main_thread()
        for _ in range(100):
            if bound:
                break
            threading.Event().wait(0.02)
        seen["bound"] = list(bound)
        return 3

    backend.launch = launch
    assert gui.host(lambda: launchgate.play(backend)) == 3
    assert seen == {"thread": False, "bound": ["game"]}
    assert gui._service._sessions == {}
    assert gui._service.provide not in screenshots._providers


def test_a_failed_launch_still_raises_from_the_host(service):
    gui, _bound = service

    def fail():
        raise RuntimeError("no game")

    with pytest.raises(RuntimeError, match="no game"):
        gui.host(fail)


@pytest.mark.parametrize(
    ("profile", "display", "hosted"),
    [
        ({"screenshot_key": "F12", "screenshot_dir": "/s"}, True, True),
        ({"screenshot_key": "F12", "screenshot_dir": "/s"}, False, False),
        ({}, True, False),
    ],
)
def test_a_cli_launch_serves_the_key_only_for_a_game_with_one(
    monkeypatch, profile, display, hosted
):
    from nadare import launchnotice
    from nadare.gui import screenshots as gui

    monkeypatch.setattr(launchnotice, "has_display", lambda: display)
    monkeypatch.setattr(screenshots, "desktop", lambda: "kde")
    monkeypatch.setattr(gui, "host", lambda run: ("hosted", run()))
    result = launchnotice.with_screenshot_key(_backend(profile), lambda: 0)
    assert result == (("hosted", 0) if hosted else 0)


def test_a_folder_on_a_dropped_drive_is_logged_not_raised(qapp, tmp_path, monkeypatch, caplog):
    from PyQt6.QtGui import QImage

    from nadare.gui import screenshots as gui

    def eio(*_args, **_kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(screenshots, "file_path", eio)
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    settings = screenshots.Settings("g", "Game", parse("Print"), tmp_path)
    assert gui._save(image, settings) is None
    assert "Input/output error" in caplog.text


def test_errors_in_the_services_slots_never_escape_to_qt(service, tmp_path, monkeypatch):
    gui, _bound = service
    shot = tmp_path / "portal.png"
    from PyQt6.QtGui import QImage

    QImage(4, 4, QImage.Format.Format_RGB32).save(str(shot))
    monkeypatch.setattr(gui, "_portal_screenshot", lambda: shot)
    monkeypatch.setattr(gui, "_save", lambda image, settings: 1 / 0)
    monkeypatch.setattr(gui.ScreenshotService, "_bind", lambda self, session: 1 / 0)
    service_ = gui.install()
    settings = screenshots.Settings("g", "Game", parse("Print"), tmp_path)
    service_._take_with_portal(settings)
    assert service_._portal_busy is False
    service_._on_start(1, settings)
    assert service_._sessions == {}
    session = gui._Session(settings)
    session.end = lambda: 1 / 0
    service_._sessions[2] = session
    service_._on_stop(2)
    assert service_._sessions == {}
