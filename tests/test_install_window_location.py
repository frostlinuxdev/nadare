# SPDX-License-Identifier: GPL-3.0-or-later
"""The install window of a game already in the Library can change the install folder.

The window offers the libraries and "Change install location…", shows where the files will
really go with that drive's free space, and saves the new place only when Install is pressed.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from nadare.core import backends, diskspace, fstype, libraries, newplace, relink
from nadare.core import process as process_core
from nadare.core.config import Config
from nadare.gui.main_window import MainWindow
from nadare.gui.quick_install import QuickInstallDialog

KIND = "direct-bd2"
TITLE = "Brown Dust 2"


def _add(cfg: Config, game: Path, **extra) -> None:
    cfg.add_profile(
        "bd2",
        backend=KIND,
        title=TITLE,
        install_dir=str(game / "install"),
        prefix=str(game / "prefix"),
        owned_dirs=[str(game)],
        owned_trees=["install_dir", "prefix"],
        **extra,
    )
    cfg.save()


def _copy(game: Path) -> Path:
    """A whole copy of the game that Nadare installed, no longer in the Library."""
    (game / "install").mkdir(parents=True)
    (game / "install" / "BrownDust II.exe").write_text("x")
    (game / "prefix" / "drive_c").mkdir(parents=True)
    (game / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": libraries.MANIFEST_SCHEMA,
                "backend": KIND,
                "title": TITLE,
                "install": "install",
                "prefix": "prefix",
                "made_by_nadare": ["install", "prefix"],
            }
        )
    )
    return game


@pytest.fixture
def rig(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)
    old, big = (tmp_path / "Games").resolve(), (tmp_path / "Big").resolve()
    old.mkdir()
    big.mkdir()
    cfg = Config.load(tmp_path / "config.json")
    cfg.data["unofficial_notice_ack"] = True
    cfg.data[libraries.CONFIG_KEY] = [{"path": str(old)}, {"path": str(big)}]
    _add(cfg, old / "Nadare" / TITLE)
    win = MainWindow(cfg)
    monkeypatch.setattr(win, "_snapshot", lambda profile: {})
    checked: list[Path] = []

    def space(backend):
        folder = Path(backend.install_dir())
        checked.append(folder)
        return 20 << 30, folder

    monkeypatch.setattr(diskspace, "install_space", space)
    monkeypatch.setattr(
        diskspace, "free_bytes", lambda p: (300 if str(p).startswith(str(big)) else 100) << 30
    )
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 20 << 30)
    shown: list[str] = []
    for kind in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: shown.append(a[2]))
    picks: list[Path] = []
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(picks.pop(0)))
    script = SimpleNamespace(run=lambda dialog: None, accept=True)

    def execute(dialog):
        script.run(dialog)
        return QDialog.DialogCode.Accepted if script.accept else QDialog.DialogCode.Rejected

    monkeypatch.setattr(QuickInstallDialog, "exec", execute)
    yield SimpleNamespace(
        win=win,
        cfg=cfg,
        old=old,
        big=big,
        shown=shown,
        picks=picks,
        script=script,
        checked=checked,
        tmp=tmp_path,
    )
    win.close()
    win.deleteLater()
    app.processEvents()


def _saved(rig) -> dict:
    return Config.load(rig.cfg.path).profiles["bd2"]


def _saved_name(rig, name: str) -> dict:
    return Config.load(rig.cfg.path).profiles[name]


def _pick(rig, folder: Path):
    rig.picks.append(folder)
    return lambda dialog: dialog.change_location()


def test_the_window_offers_the_button_and_the_libraries(rig):
    seen = {}

    def look(dialog):
        seen["button"] = not dialog.change_button.isHidden()
        combo = dialog.library_combo
        seen["libraries"] = [combo.itemData(i) for i in range(combo.count())]
        seen["folder"] = dialog.folder_text

    rig.script.run = look
    before = _saved(rig)
    assert rig.win._confirm_download("bd2")
    assert seen["button"]
    assert seen["libraries"] == ["", str(rig.big)]  # where it is now, then the others
    assert seen["folder"] == str(rig.old / "Nadare" / TITLE / "install")
    assert _saved(rig) == before


def test_another_library_shows_the_real_folder_and_is_saved_on_install(rig):
    home = rig.big / "Nadare" / TITLE
    seen = {}

    def run(dialog):
        dialog.library_combo.setCurrentIndex(1)
        seen["text"] = dialog.folder_text, dialog._free

    rig.script.run = run
    assert rig.win._confirm_download("bd2")
    assert seen["text"] == (str(home / "install"), "300 GiB free")
    assert rig.checked[-1] == home / "install"  # the space check looked at the new drive
    saved = _saved(rig)
    assert saved["install_dir"] == str(home / "install")
    assert saved["prefix"] == str(home / "prefix")
    assert saved["owned_dirs"] == [str(home)]
    assert sorted(saved["owned_trees"]) == ["install_dir", "prefix"]
    assert not home.exists()  # nothing is made before the install


def test_cancel_after_changing_the_folder_changes_nothing(rig):
    before = rig.cfg.path.read_text()
    rig.script.run = _pick(rig, rig.big)
    rig.script.accept = False
    assert not rig.win._confirm_download("bd2")
    assert rig.cfg.path.read_text() == before


def test_a_new_folder_becomes_a_library(rig):
    new = (rig.tmp / "Third").resolve()
    new.mkdir()
    rig.script.run = _pick(rig, new)
    assert rig.win._confirm_download("bd2")
    assert _saved(rig)["install_dir"] == str(new / "Nadare" / TITLE / "install")
    assert new in libraries.library_roots(Config.load(rig.cfg.path))


@pytest.mark.parametrize("inside", ["", "Nadare", f"Nadare/{TITLE}", f"Nadare/{TITLE}/install"])
def test_picking_where_it_already_goes_keeps_the_same_folder(rig, inside):
    """No "Brown Dust 2 2", and no Nadare folder inside a game folder."""
    want = rig.old / "Nadare" / TITLE / "install"
    rig.script.run = _pick(rig, rig.old / inside)
    assert rig.win._confirm_download("bd2")
    assert _saved(rig)["install_dir"] == str(want)


def _locked(rig, monkeypatch) -> Path:
    """A folder that cannot be written to, also for root (CI), who ignores its mode."""
    locked = (rig.tmp / "Locked").resolve()
    locked.mkdir()
    real = fstype.write_problem

    def problem(folder):
        if Path(folder).is_relative_to(locked):
            return f"{folder} is not writable. Pick another folder."
        return real(folder)

    monkeypatch.setattr(fstype, "write_problem", problem)
    return locked


@pytest.mark.parametrize("bad", ["/", "locked", "home"])
def test_a_place_games_cannot_go_is_refused_in_the_window(rig, monkeypatch, bad):
    seen = {}
    places = {"/": Path("/"), "locked": _locked(rig, monkeypatch), "home": Path.home()}

    def run(dialog):
        rig.picks.append(places[bad])
        dialog.change_location()
        seen.update(text=dialog.summary_label.text(), folder=dialog.folder_text)
        seen["on"] = dialog.install_button.isEnabled()

    rig.script.run = run
    before = _saved(rig)
    assert rig.win._confirm_download("bd2")
    assert seen["text"].count("Pick a") == 1  # the reason, and what to do, said once
    assert seen["folder"] == str(rig.old / "Nadare" / TITLE / "install") and seen["on"]
    assert _saved(rig) == before


def test_a_drive_without_room_turns_install_off_and_back_on(rig, monkeypatch):
    def space(backend):
        if str(backend.install_dir()).startswith(str(rig.big)):
            raise backends.BackendError("Not enough disk space", code=4)
        return 20 << 30, Path(backend.install_dir())

    monkeypatch.setattr(diskspace, "install_space", space)
    states = []

    def run(dialog):
        rig.picks.append(rig.big)
        dialog.change_location()
        states.append((dialog.install_button.isEnabled(), "Not enough" in dialog.summary_text))
        dialog.library_combo.setCurrentIndex(0)
        states.append((dialog.install_button.isEnabled(), "Not enough" in dialog.summary_text))

    rig.script.run = run
    assert rig.win._confirm_download("bd2")
    assert states == [(False, True), (True, False)]


def test_a_refused_folder_does_not_hide_why_install_is_off(rig, monkeypatch):
    def space(backend):
        raise backends.BackendError("Not enough disk space", code=4)

    monkeypatch.setattr(diskspace, "install_space", space)
    locked = _locked(rig, monkeypatch)
    seen = {}

    def run(dialog):
        rig.picks.append(locked)
        dialog.change_location()
        seen.update(text=dialog.summary_label.text(), on=dialog.install_button.isEnabled())

    rig.script.run = run
    assert not rig.win._confirm_download("bd2")
    assert str(locked) in seen["text"] and "Not enough disk space" in seen["text"]
    assert not seen["on"]


def test_a_game_without_an_ownership_record_still_shows_its_library(rig):
    for key in ("owned_dirs", "owned_trees"):
        rig.cfg.profiles["bd2"].pop(key)
    rig.cfg.save()
    seen = []

    def run(dialog):
        combo = dialog.library_combo
        seen.append([(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())])

    rig.script.run = run
    assert rig.win._confirm_download("bd2")
    old, big = libraries.display_path(rig.old), libraries.display_path(rig.big)
    assert seen == [[(old, ""), (big, str(rig.big))]]


def test_a_copy_already_in_that_library_is_used(rig):
    """The files there are kept, not downloaded again into a second folder."""
    home = _copy(rig.big / "Nadare" / TITLE)
    rig.script.run = _pick(rig, rig.big)
    assert rig.win._confirm_download("bd2")
    assert _saved(rig)["install_dir"] == str(home / "install")
    assert (home / "install" / "BrownDust II.exe").read_text() == "x"


def test_another_games_folder_of_that_name_is_left_alone(rig):
    other = rig.big / "Nadare" / TITLE
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("mine")
    rig.script.run = _pick(rig, rig.big)
    assert rig.win._confirm_download("bd2")
    assert _saved(rig)["install_dir"] == str(rig.big / "Nadare" / f"{TITLE} 2" / "install")
    assert (other / "notes.txt").read_text() == "mine"


def test_files_already_in_the_folder_keep_the_place_fixed(rig):
    """Those files would be left behind; Settings moves them."""
    install = rig.old / "Nadare" / TITLE / "install"
    install.mkdir(parents=True)
    (install / "part.pak").write_text("x")
    seen = []
    rig.script.run = lambda d: seen.append((d.change_button.isHidden(), d.library_combo))
    assert rig.win._confirm_download("bd2")
    assert seen == [(True, None)]


def test_a_recorded_game_on_a_missing_drive_is_not_replanned(rig):
    game = rig.old / "Nadare" / TITLE
    rig.cfg.profiles["bd2"]["installed_paths"] = {
        "install_dir": str(game / "install"),
        "prefix": str(game / "prefix"),
    }
    assert not newplace.can_change(rig.cfg, "bd2")


def test_a_failed_save_starts_nothing_and_keeps_the_old_place(rig, monkeypatch):
    before = json.dumps(rig.cfg.profiles["bd2"], sort_keys=True)
    rig.script.run = _pick(rig, rig.big)

    def full():
        raise OSError("disk full")

    monkeypatch.setattr(rig.cfg, "save", full)
    assert not rig.win._confirm_download("bd2")
    assert json.dumps(rig.cfg.profiles["bd2"], sort_keys=True) == before
    assert any("disk full" in text for text in rig.shown)


def test_another_window_installing_the_game_refuses_the_change(rig):
    lock = process_core.OperationLock("bd2")
    lock.acquire()
    try:
        rig.script.run = _pick(rig, rig.big)
        before = _saved(rig)
        assert not rig.win._confirm_download("bd2")
        assert _saved(rig) == before and rig.shown
    finally:
        lock.release()


def test_the_current_library_picked_again_is_not_listed_twice(rig):
    counts = []

    def run(dialog):
        before = dialog.library_combo.count()
        for folder in (rig.old, rig.old / "Nadare" / TITLE, rig.big, rig.big / "Nadare"):
            rig.picks.append(folder)
            dialog.change_location()
            counts.append(
                (dialog.library_combo.count() - before, dialog.library_combo.currentIndex())
            )

    rig.script.run = run
    rig.script.accept = False
    assert not rig.win._confirm_download("bd2")
    assert counts == [(0, 0), (0, 0), (0, 1), (0, 1)]


def test_a_folder_taken_while_the_window_was_open_is_not_used(rig):
    def run(dialog):
        rig.picks.append(rig.big)
        dialog.change_location()
        taken = rig.big / "Nadare" / TITLE
        taken.mkdir(parents=True)
        (taken / "other.txt").write_text("x")

    rig.script.run = run
    before = _saved(rig)
    assert not rig.win._confirm_download("bd2")
    assert _saved(rig) == before and rig.shown


def test_a_drive_unplugged_while_the_window_was_open_is_not_used(rig):
    place = newplace.plan(rig.cfg, "bd2", rig.big)
    before = _saved(rig)
    with pytest.raises(relink.RelinkError):  # the empty mount point is on another drive
        newplace.commit(rig.cfg, "bd2", dataclasses.replace(place, device=place.device + 1))
    rig.big.rmdir()
    with pytest.raises(relink.RelinkError):
        newplace.commit(rig.cfg, "bd2", place)
    assert _saved(rig) == before


def test_files_that_arrive_while_the_window_was_open_are_not_left_behind(rig):
    place = newplace.plan(rig.cfg, "bd2", rig.big)
    install = rig.old / "Nadare" / TITLE / "install"
    install.mkdir(parents=True)
    (install / "part.pak").write_text("x")
    with pytest.raises(relink.RelinkError, match="has files now"):
        newplace.commit(rig.cfg, "bd2", place)


def test_a_windows_drive_and_a_read_only_folder_are_refused(rig, monkeypatch):
    with pytest.raises(relink.RelinkError):
        newplace.plan(rig.cfg, "bd2", _locked(rig, monkeypatch))
    monkeypatch.setattr(fstype, "_mount_of", lambda path: ("ntfs3", "8:1"))
    with pytest.raises(relink.RelinkError):
        newplace.plan(rig.cfg, "bd2", rig.big)


def test_a_prefix_game_uses_its_copy_in_that_library(rig):
    home = rig.big / "Nadare" / "CZN"
    (home / "prefix" / "drive_c").mkdir(parents=True)
    (home / libraries.MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema": libraries.MANIFEST_SCHEMA,
                "backend": "stove-czn",
                "title": "CZN",
                "prefix": "prefix",
                "made_by_nadare": ["prefix"],
            }
        )
    )
    rig.cfg.add_profile(
        "czn", backend="stove-czn", title="CZN", prefix=str(rig.old / "Nadare" / "CZN" / "prefix")
    )
    rig.cfg.save()
    newplace.commit(rig.cfg, "czn", newplace.plan(rig.cfg, "czn", rig.big))
    assert _saved_name(rig, "czn")["prefix"] == str(home / "prefix")


def test_the_quality_and_the_folder_are_both_kept(rig, monkeypatch):
    """WuWa: another quality in another folder is sized there, and both are saved."""
    game = rig.old / "Nadare" / "WuWa"
    rig.cfg.add_profile(
        "ww",
        backend="direct-wuwa",
        title="WuWa",
        install_dir=str(game / "install"),
        prefix=str(game / "prefix"),
    )
    rig.cfg.save()
    picked = {}

    def run(dialog):
        rig.picks.append(rig.big)
        dialog.change_location()
        combo = dialog.choice_combo
        combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())
        picked.update(value=combo.currentData(), folder=dialog.folder_text)

    rig.script.run = run
    option = backends.install_choice("direct-wuwa")[0]
    assert rig.win._confirm_download("ww")
    saved = _saved_name(rig, "ww")
    assert picked["folder"] == saved["install_dir"]
    assert saved["install_dir"] == str(rig.big / "Nadare" / "WuWa" / "install")
    assert saved[option.key] == picked["value"]


def test_the_default_library_is_not_a_target(rig):
    with pytest.raises(relink.RelinkError):
        newplace.plan(rig.cfg, "bd2", libraries.default_root())


def test_a_game_that_is_only_a_prefix_moves_its_prefix(rig):
    old = rig.old / "Nadare" / "CZN"
    rig.cfg.add_profile("czn", backend="stove-czn", title="CZN", prefix=str(old / "prefix"))
    rig.cfg.save()
    assert newplace.can_change(rig.cfg, "czn")
    newplace.commit(rig.cfg, "czn", newplace.plan(rig.cfg, "czn", rig.big))
    saved = Config.load(rig.cfg.path).profiles["czn"]
    assert saved["prefix"] == str(rig.big / "Nadare" / "CZN" / "prefix")
    assert not saved.get("install_dir")


def test_a_native_game_and_a_custom_game_are_not_offered(rig, tmp_path):
    rig.cfg.add_profile("osu", backend="native-osu", title="osu!", install_dir=str(tmp_path / "o"))
    rig.cfg.add_profile("mine", backend="wine", title="Mine", prefix=str(tmp_path / "p"))
    assert not newplace.can_change(rig.cfg, "osu")
    assert not newplace.can_change(rig.cfg, "mine")
