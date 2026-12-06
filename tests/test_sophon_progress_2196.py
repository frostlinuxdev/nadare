# SPDX-License-Identifier: GPL-3.0-or-later
"""#2196: a HoYo install shows one bar across all of its Sophon packages, names the voice packs,
shows a rate while it installs, and says when it checks the files already on disk."""

from __future__ import annotations

import pytest

from nadare.core import directdl, download, sophon
from nadare.core.events import Event

GIB = 1 << 30


def _pkg(name: str, size: int) -> sophon.SophonPackage:
    return sophon.SophonPackage(name, "https://x/m", "https://x/c", "m-" + name, size)


# ---- names ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("zzz-3.4.0", "the game files"),
        ("zzz-3.4.0-audio-en-us", "English voices"),
        ("zzz-3.4.0-audio-ja-jp-10101", "Japanese voices"),
        ("game-audio-zh-cn", "Chinese voices"),
        ("hsr-3.1.0-audio-ko-kr", "Korean voices"),
        ("zzz-3.4.0-audio-xx-yy", "voices (xx-yy)"),
    ],
)
def test_package_labels(name, label):
    assert sophon.describe(_pkg(name, 1)) == label


def test_step_lines_number_the_parts_of_one_voice_pack():
    pkgs = [
        _pkg("zzz-3.4.0", 60 * GIB),
        _pkg("zzz-3.4.0-audio-en-us-10100", 10),
        _pkg("zzz-3.4.0-audio-en-us-10101", 10),
        _pkg("zzz-3.4.0-audio-en-us", 2 * GIB),
        _pkg("zzz-3.4.0-audio-ja-jp", 2 * GIB),
    ]
    assert directdl._sophon_steps(pkgs) == [
        "Installing the game files (1 of 5)",
        "Installing English voices, part 1 of 3 (2 of 5)",
        "Installing English voices, part 2 of 3 (3 of 5)",
        "Installing English voices, part 3 of 3 (4 of 5)",
        "Installing Japanese voices (5 of 5)",
    ]


def test_a_single_package_keeps_a_plain_step():
    assert directdl._sophon_steps([_pkg("zzz-3.4.0", 1)]) == ["Installing the game files"]


# ---- one bar across packages ----------------------------------------------------------------
def _run(tmp_path, monkeypatch, pkgs, per_pkg):
    """Sync a Sophon-only plan; each fake package reports (done, total) pairs."""

    def fake_sync(pkg, dest, *, emit=None, **kwargs):
        say = emit or (lambda e: None)
        for done, total in per_pkg[pkg.name]:
            download._emit_progress(say, "install", done, total)

    monkeypatch.setattr(sophon, "sync_package", fake_sync)
    events: list[Event] = []
    plan = directdl.Plan(game_tag="zzz", version="3.4.0", files=(), sophon=tuple(pkgs))
    directdl.sync(plan, tmp_path / "game", emit=events.append, verify=False)
    return events


def test_progress_never_resets_between_packages(tmp_path, monkeypatch):
    pkgs = [_pkg("zzz-3.4.0", 100), _pkg("zzz-3.4.0-audio-en-us", 50)]
    events = _run(
        tmp_path,
        monkeypatch,
        pkgs,
        {"zzz-3.4.0": [(50, 100), (100, 100)], "zzz-3.4.0-audio-en-us": [(0, 50), (50, 50)]},
    )
    bars = [(e.data["done"], e.data["total"], e.progress) for e in events if e.kind == "progress"]
    assert bars == [
        (50, 150, 50 / 150),
        (100, 150, 100 / 150),
        (100, 150, 100 / 150),
        (150, 150, 1.0),
    ]
    last = [e for e in events if e.kind == "progress"][-1]
    assert last.data["part"] == 2 and last.data["parts"] == 2
    assert last.data["package_done"] == 50 and last.data["package_total"] == 50
    assert "150 B / 150 B" in last.message


def test_the_manifest_total_replaces_the_planned_size(tmp_path, monkeypatch):
    # The plan's size is the publisher's figure; the manifest's own sum wins once known.
    pkgs = [_pkg("zzz-3.4.0", 100), _pkg("zzz-3.4.0-audio-en-us", 50)]
    events = _run(
        tmp_path,
        monkeypatch,
        pkgs,
        {"zzz-3.4.0": [(120, 120)], "zzz-3.4.0-audio-en-us": [(50, 50)]},
    )
    bars = [(e.data["done"], e.data["total"]) for e in events if e.kind == "progress"]
    assert bars == [(120, 170), (170, 170)]


def test_one_package_progress_passes_through_unchanged(tmp_path, monkeypatch):
    events = _run(tmp_path, monkeypatch, [_pkg("zzz-3.4.0", 100)], {"zzz-3.4.0": [(40, 100)]})
    bar = [e for e in events if e.kind == "progress"][0]
    assert (bar.data["done"], bar.data["total"]) == (40, 100)
    assert "part" not in bar.data


def test_voice_packs_are_announced_before_the_game(tmp_path, monkeypatch):
    pkgs = [_pkg("zzz-3.4.0", 60 * GIB), _pkg("zzz-3.4.0-audio-en-us", 2 * GIB)]
    events = _run(tmp_path, monkeypatch, pkgs, {p.name: [] for p in pkgs})
    steps = [e.message for e in events if e.kind == "step"]
    assert any("then English voices (2 GiB)" in s for s in steps), steps
    assert "Installing English voices (2 of 2)" in steps


# ---- the hash scan says what it does ---------------------------------------------------------
def test_checking_line_is_throttled_and_ends_at_the_total():
    steps: list[str] = []
    tick = sophon._checking_reporter(lambda e: steps.append(e.message), 2500, every=1000)
    for _ in range(2500):
        tick()
    assert steps == [
        "Checking the files already on disk: 1,000 of 2,500",
        "Checking the files already on disk: 2,000 of 2,500",
        "Checking the files already on disk: 2,500 of 2,500",
    ]


# ---- the GUI shows a rate while installing ----------------------------------------------------
def test_install_progress_gets_a_speed(monkeypatch):
    from nadare.gui.game_view_parts import busy

    class Host:
        _speed = busy_speed = None

    class Meter:
        def update(self, done, now):
            return 50 * 1024 * 1024

    host = Host()
    host._speed = Meter()
    event = Event("progress", "install: 1 GiB / 2 GiB", 0.5, {"stage": "install", "done": 1})
    assert busy.BusyMixin._with_speed(host, event).endswith("MiB/s")
    other = Event("progress", "unpack: 3 / 9", 0.3, {"stage": "unpack", "done": 3})
    assert busy.BusyMixin._with_speed(host, other) == "unpack: 3 / 9"


# ---- the Downloads page keeps one bar too -----------------------------------------------------
def test_later_package_steps_say_they_continue_the_same_bar(tmp_path, monkeypatch):
    pkgs = [_pkg("zzz-3.4.0", 100), _pkg("zzz-3.4.0-audio-en-us", 50)]
    events = _run(tmp_path, monkeypatch, pkgs, {p.name: [] for p in pkgs})
    installing = [e for e in events if e.kind == "step" and e.message.startswith("Installing")]
    flags = [bool(e.data.get("same_bar")) for e in installing]
    # The overview and the first package start the bar; every later package continues it.
    assert flags == [False, False, True]


def test_downloads_page_keeps_progress_over_a_same_bar_step(qapp, tmp_path, monkeypatch):
    from nadare.core import updatecheck
    from nadare.core.config import Config
    from nadare.gui.main_window import MainWindow

    monkeypatch.setattr(updatecheck, "check_latest", lambda: None)
    window = MainWindow(Config.load(tmp_path / "config.json"))
    try:
        window._track_download_progress(
            "g",
            Event("progress", "install: 1 / 2", 0.5, {"stage": "install", "done": 1, "total": 2}),
        )
        window._track_download_progress(
            "g", Event("step", "Installing English voices (2 of 2)", data={"same_bar": True})
        )
        fraction, detail, _ = window._download_progress["g"]
        assert fraction == 0.5
        assert detail == "Installing English voices (2 of 2)"
        assert "g" in window._download_eta
        window._track_download_progress("g", Event("step", "Unpacking"))
        assert window._download_progress["g"][0] is None
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
