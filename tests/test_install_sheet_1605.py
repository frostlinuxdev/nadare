# SPDX-License-Identifier: GPL-3.0-or-later
"""#1605: one pre-install sheet, and an unofficial notice accepted once for the app.

DNA used to ask three times before its first download (account notice, unofficial box, size
box); every other Store game asked twice. Now one sheet says all of it, and the unofficial
text is remembered for the whole app rather than per game type.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox

from nadare.core import backends, diskspace
from nadare.core.config import Config
from nadare.gui.dialog_layout import reflow
from nadare.gui.main_window import MainWindow
from nadare.gui.notice import AccountNoticeDialog
from nadare.gui.quick_install import QuickInstallDialog

DNA = "direct-dna"  # unofficial notice + an account notice + a multi-GB download
PLAIN = "stellasora-yostar"  # unofficial notice + a multi-GB download


def _text(dialog: QuickInstallDialog) -> str:
    return "\n".join(label.text() for label in dialog.findChildren(QLabel))


@pytest.fixture
def sheet(tmp_path, monkeypatch):
    """A window whose fresh installs show one stubbed sheet and start nothing real."""
    app = QApplication.instance() or QApplication([])
    monkeypatch.delenv("NADARE_ASSUME_NOTICES", raising=False)
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("dna", backend=DNA, title="Duet Night Abyss")
    cfg.add_profile("plain", backend=PLAIN, title="Stella Sora")
    win = MainWindow(cfg)
    # No status yet: a profile added to an empty library is a fresh install.
    monkeypatch.setattr(win, "_snapshot", lambda profile: {})
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (2 << 30, tmp_path))
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 100 << 30)
    # The sheet's "Download" line is the download figure, not the space check's.
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 2 << 30)
    dialogs: list[QuickInstallDialog] = []
    starts: list[tuple[str, str]] = []
    answer = [True]

    def execute(dialog):
        dialogs.append(dialog)
        return QDialog.DialogCode.Accepted if answer[0] else QDialog.DialogCode.Rejected

    monkeypatch.setattr(QuickInstallDialog, "exec", execute)
    monkeypatch.setattr(AccountNoticeDialog, "exec", lambda self: pytest.fail("extra account box"))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: pytest.fail("extra message box"))
    monkeypatch.setattr(
        win,
        "_start",
        lambda p, op, *a, **kw: (starts.append((p, op)) if op == "install" else None) or True,
    )
    yield win, cfg, dialogs, starts, answer
    win.close()
    win.deleteLater()
    app.processEvents()


def test_dna_first_install_is_one_sheet_with_all_three_parts(sheet):
    win, cfg, dialogs, starts, _ = sheet
    win._current_profile = "dna"
    win._on_game_action("install")

    assert len(dialogs) == 1
    dialog = dialogs[0]
    text = _text(dialog)
    assert dialog.windowTitle() == "Install Duet Night Abyss"
    assert "Download: about 2 GiB." in text  # the download size, not the space stub
    assert "100 GiB free" in text  # free space on the target
    assert "Nadare is an unofficial launcher" in text
    assert reflow(backends.get(DNA).account_notice) in text
    assert dialog.install_button.text() == "Install"
    assert dialog.install_button.isDefault()
    assert dialog.cancel_button.text() == "Cancel"
    assert dialog.change_button.isHidden()  # the page fixes the folder

    saved = Config.load(cfg.path)
    assert saved.profile("dna")["accept_account_notice"] is True
    assert saved.data["unofficial_notice_ack"] is True
    assert starts == [("dna", "install")]


def test_a_second_game_type_after_accepting_has_no_unofficial_text(sheet):
    win, cfg, dialogs, starts, _ = sheet
    win._current_profile = "dna"
    win._on_game_action("install")
    win._current_profile = "plain"
    win._on_game_action("install")

    assert len(dialogs) == 2
    second = dialogs[1]
    assert second.notice_text == ""
    assert "Nadare is an unofficial launcher" not in _text(second)
    assert "Download: about 2 GiB." in second.summary_text
    assert second.install_button.isDefault()
    assert starts == [("dna", "install"), ("plain", "install")]


def test_store_dna_uses_one_sheet_and_records_both_acceptances(sheet):
    win, cfg, dialogs, starts, _ = sheet
    cfg.remove_profile("dna")
    win._store_install(DNA)

    assert len(dialogs) == 1
    assert reflow(backends.get(DNA).account_notice) in _text(dialogs[0])
    profile = next(p for p in cfg.profiles if cfg.profiles[p]["backend"] == DNA)
    saved = Config.load(cfg.path)
    assert saved.profile(profile)["accept_account_notice"] is True
    assert saved.data["unofficial_notice_ack"] is True
    assert starts == [(profile, "install")]


@pytest.mark.parametrize("store", [False, True])
def test_cancel_downloads_nothing_and_records_no_acceptance(sheet, store):
    win, cfg, dialogs, starts, answer = sheet
    answer[0] = False
    if store:
        cfg.remove_profile("dna")
        win._store_install(DNA)
        assert all(p["backend"] != DNA for p in cfg.profiles.values())
    else:
        win._current_profile = "dna"
        win._on_game_action("install")
        assert not cfg.profile("dna").get("accept_account_notice")

    assert len(dialogs) == 1 and starts == []
    assert not cfg.data.get("unofficial_notice_ack")


def test_a_small_download_with_nothing_to_say_shows_no_sheet(sheet, monkeypatch):
    win, cfg, dialogs, starts, _ = sheet
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (100, "/tmp"))
    monkeypatch.setattr(backends, "install_size_hint", lambda kind: 100)
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 100)

    win._current_profile = "plain"
    win._on_game_action("install")

    assert dialogs == []
    assert starts == [("plain", "install")]


def test_a_small_store_install_keeps_its_one_sheet(sheet, monkeypatch):
    """The Store sheet also picks the library and version, so it is not dropped (#1536)."""
    win, cfg, dialogs, starts, _ = sheet
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(backends, "install_size_hint", lambda kind: 100)
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 100)
    cfg.remove_profile("plain")

    win._store_install(PLAIN)

    assert len(dialogs) == 1
    assert dialogs[0].notice_text == "" and dialogs[0].account_notice_text == ""
    assert dialogs[0].library_combo is not None
    assert "100 B" in dialogs[0].summary_text
    assert "2 GiB" not in dialogs[0].summary_text
    assert starts and starts[0][1] == "install"


@pytest.mark.parametrize("operation", ["install", "login", "launch"])
def test_an_old_per_game_acceptance_counts_for_the_whole_app(sheet, operation):
    win, cfg, dialogs, _, _ = sheet
    cfg.data["unofficial_notice_ack"] = ["direct-dna"]  # what older versions wrote
    cfg.save()

    assert win._confirm_action("plain", operation)

    assert len(dialogs) == (1 if operation == "install" else 0)
    if dialogs:
        assert dialogs[0].notice_text == ""
    assert Config.load(cfg.path).data["unofficial_notice_ack"] is True


@pytest.mark.parametrize(
    "status",
    [
        SimpleNamespace(state="installed", data={}),
        SimpleNamespace(state="not_installed", data={"incomplete": True}),
    ],
)
def test_an_installed_or_resuming_game_shows_no_sheet(sheet, monkeypatch, status):
    win, cfg, dialogs, _, _ = sheet
    cfg.profile("dna")["accept_account_notice"] = True
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(win, "_snapshot", lambda profile: {"status": status})

    assert win._confirm_action("dna", "install")
    assert dialogs == []


def test_failed_unofficial_save_keeps_the_previous_acceptance(sheet, monkeypatch):
    win, cfg, _, _, _ = sheet
    cfg.data["unofficial_notice_ack"] = []
    monkeypatch.setattr(cfg, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)

    win._remember_unofficial()

    assert cfg.data["unofficial_notice_ack"] == []
    assert not win._unofficial_accepted()


def test_store_account_save_failure_does_not_start_install(sheet, monkeypatch):
    win, cfg, _, starts, _ = sheet
    cfg.remove_profile("dna")
    save = cfg.save

    def save_unless_accepting_account():
        if any(p.get("accept_account_notice") for p in cfg.profiles.values()):
            raise OSError("disk full")
        save()

    monkeypatch.setattr(cfg, "save", save_unless_accepting_account)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    win._store_install(DNA)

    assert starts == []
    assert not cfg.data.get("unofficial_notice_ack")


def test_dna_sheet_fits_a_short_screen(sheet, monkeypatch):
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QScreen
    from PyQt6.QtWidgets import QScrollArea

    win, _, dialogs, _, _ = sheet
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1024, 600))
    win._confirm_download("dna")
    dialog = dialogs[0]
    dialog.show()
    QApplication.processEvents()
    try:
        assert dialog.height() <= 560
        area = dialog.findChild(QScrollArea)
        assert area is not None
        assert area.verticalScrollBar().maximum() > 0
        assert dialog.install_button.isVisible()
        bottom = dialog.install_button.mapTo(dialog, dialog.install_button.rect().bottomRight())
        assert bottom.y() < 560
    finally:
        dialog.hide()


def test_the_account_notice_flows_as_paragraphs_in_the_wide_sheet(qapp):
    """Notices are hard-wrapped for the old fixed-width box; the sheet reflows them."""
    dialog = QuickInstallDialog(
        "Game",
        notice="",
        describe=lambda _f: ("/games/x", "", ""),
        account_notice="It may be\nagainst the terms.\n\nSecond\nparagraph.",
    )
    texts = [label.text() for label in dialog.findChildren(QLabel)]
    assert "It may be against the terms.\n\nSecond paragraph." in texts
    dialog.deleteLater()


def testreflow_keeps_list_items_on_their_own_lines():
    text = "Steps:\n- one\n  more\n- two\n1. three"
    assert reflow(text) == "Steps:\n- one more\n- two\n1. three"


def _use_bpsr_hints(monkeypatch):
    from nadare.backends.direct import BpsrBackend

    monkeypatch.setattr(
        backends, "download_size_hint", lambda kind: BpsrBackend.download_size_hint
    )
    monkeypatch.setattr(
        backends, "install_space_hint", lambda kind: BpsrBackend.install_space_hint
    )
    return BpsrBackend


def test_a_space_failure_still_explains_the_peak(sheet, monkeypatch, tmp_path):
    """BPSR with 60 GiB free: the check fails, but the sheet still says the peak (with margin)."""
    from nadare.core.backends import BackendError
    from nadare.core.diskspace import human_size

    win, cfg, dialogs, starts, _ = sheet
    cfg.add_profile("bpsr", backend="direct-bpsr", title="Blue Protocol: Star Resonance")
    peak_hint = _use_bpsr_hints(monkeypatch)

    def too_little(backend):
        raise BackendError("Not enough disk space on /: need 95 GiB, 60 GiB free", code=4)

    monkeypatch.setattr(diskspace, "install_space", too_little)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 60 << 30)

    win._current_profile = "bpsr"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert f"Download: about {human_size(peak_hint.download_size_hint)}." in text
    assert (
        f"Keep about {human_size(diskspace.free_needed(peak_hint.install_space_hint))} free"
        " while it installs." in text
    )
    assert "60 GiB free" in text
    assert not dialogs[0].install_button.isEnabled()
    assert starts == []


def test_a_smaller_space_figure_does_not_get_the_keep_sentence(sheet, monkeypatch, tmp_path):
    """Only a *larger* peak is worth a second sentence (same guard as the Store sheet)."""
    win, cfg, dialogs, starts, _ = sheet
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 2 << 30)
    monkeypatch.setattr(backends, "install_space_hint", lambda kind: 1 << 30)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (1 << 30, tmp_path))

    win._current_profile = "plain"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert "Download: about 2 GiB." in text
    assert "Keep about" not in text
    assert starts == [("plain", "install")]


def test_a_peak_that_formats_the_same_does_not_get_the_keep_sentence(
    sheet, monkeypatch, tmp_path
):
    """One byte more is not a different figure once formatted; do not repeat it."""
    win, cfg, dialogs, starts, _ = sheet
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 2 << 30)
    monkeypatch.setattr(backends, "install_space_hint", lambda kind: (2 << 30) + 1)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: ((2 << 30) + 1, tmp_path))

    win._current_profile = "plain"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert "Download: about 2 GiB." in text
    assert "Keep about" not in text


def test_a_big_peak_still_asks_even_when_the_download_is_small(sheet, monkeypatch, tmp_path):
    """The download is under the threshold but its unpacking peak is not: still ask."""
    win, cfg, dialogs, starts, _ = sheet
    cfg.data["unofficial_notice_ack"] = True
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 100)
    monkeypatch.setattr(backends, "install_space_hint", lambda kind: 2 << 30)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (2 << 30, tmp_path))

    win._current_profile = "plain"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert "Download: about 100 B." in text
    keep = diskspace.human_size(diskspace.free_needed(2 << 30))
    assert f"Keep about {keep} free while it installs." in text


def test_bpsr_sheet_names_the_download_and_the_peak(sheet, monkeypatch, tmp_path):
    """BPSR's download and its unpacking peak differ, so the sheet says both."""
    from nadare.core.diskspace import human_size

    win, cfg, dialogs, starts, _ = sheet
    cfg.add_profile("bpsr", backend="direct-bpsr", title="Blue Protocol: Star Resonance")
    cfg.data["unofficial_notice_ack"] = True
    bpsr = _use_bpsr_hints(monkeypatch)
    monkeypatch.setattr(
        diskspace, "install_space", lambda backend: (bpsr.install_space_hint, tmp_path)
    )

    win._current_profile = "bpsr"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert f"Download: about {human_size(bpsr.download_size_hint)}." in text
    keep = human_size(diskspace.free_needed(bpsr.install_space_hint))
    assert f"Keep about {keep} free while it installs." in text
    assert starts == [("bpsr", "install")]


def test_wuwa_sheet_download_is_the_chosen_quality_not_the_generic_hint(
    sheet, monkeypatch, tmp_path
):
    """An install-choice game downloads its picked quality, not the generic size."""
    from nadare.core.diskspace import human_size

    win, cfg, dialogs, starts, _ = sheet
    cfg.add_profile("wuwa", backend="direct-wuwa", title="Wuthering Waves")
    cfg.profile("wuwa")["wuwa_quality"] = "uhd"
    chosen = 99 << 30
    # The generic hint would print 80 GiB, so a stale fallback is visible.
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 80 << 30)
    monkeypatch.setattr(backends, "install_space_hint", lambda kind: 80 << 30)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (chosen, tmp_path))

    win._current_profile = "wuwa"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    assert f"Download: about {human_size(chosen)}." in text
    assert "Keep about" not in text  # the chosen quality is both the download and the peak
    assert dialogs[0].choice_value == "uhd"  # the saved quality, not the option's default
    assert starts == [("wuwa", "install")]


def _kept(win, monkeypatch, kept: int) -> None:
    status = SimpleNamespace(state="not_installed", data={"kept_bytes": kept})
    monkeypatch.setattr(win, "_snapshot", lambda profile: {"status": status})


def test_a_game_with_missing_files_asks_for_the_rest_not_the_whole_game(
    sheet, monkeypatch, tmp_path
):
    """The page said 28 GiB is still here and the sheet still asked for all 80 (#2580)."""
    win, cfg, dialogs, starts, _ = sheet
    _kept(win, monkeypatch, 28 << 30)
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 80 << 30)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (80 << 30, tmp_path))
    win._current_profile = "plain"
    win._on_game_action("install")
    text = _text(dialogs[0])
    assert "Download: about 52 GiB; 28 GiB is already here." in text
    assert "in Settings" not in text  # a game without a choice names none
    assert "80 GiB" not in text
    assert "Keep about" not in text
    assert starts == [("plain", "install")]


def test_kept_files_as_big_as_the_game_do_not_promise_a_size(sheet, monkeypatch, tmp_path):
    """Kept files can be old or damaged, so nothing left to count is not "no download"."""
    win, cfg, dialogs, starts, _ = sheet
    _kept(win, monkeypatch, 90 << 30)
    monkeypatch.setattr(backends, "download_size_hint", lambda kind: 80 << 30)
    monkeypatch.setattr(diskspace, "install_space", lambda backend: (80 << 30, tmp_path))
    win._current_profile = "plain"
    win._on_game_action("install")
    text = _text(dialogs[0])
    assert "Download: only the missing or damaged files; 90 GiB is already here." in text
    assert "Keep about" not in text


_REAL_INSTALL_SPACE = diskspace.install_space


def test_the_keep_free_figure_is_the_one_the_space_check_needs(sheet, monkeypatch, tmp_path):
    """A real failed check (60 GiB free): the keep-free figure is the error's need."""
    import re

    win, cfg, dialogs, starts, _ = sheet
    cfg.add_profile("bpsr", backend="direct-bpsr", title="Blue Protocol: Star Resonance")
    _use_bpsr_hints(monkeypatch)
    monkeypatch.setattr(diskspace, "install_space", _REAL_INSTALL_SPACE)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 60 << 30)
    monkeypatch.setattr(diskspace, "tree_bytes", lambda path, **_: 0)

    win._current_profile = "bpsr"
    win._on_game_action("install")

    assert len(dialogs) == 1
    text = _text(dialogs[0])
    need = re.search(r"need (\S+ \S+),", text)
    keep = re.search(r"Keep about (\S+ \S+) free while it installs\.", text)
    assert need and keep, text
    assert keep.group(1) == need.group(1)
    assert starts == []


NTE_UHD, NTE_HD = 80 << 30, 66 << 30


@pytest.fixture
def nte_sheet(sheet, monkeypatch, tmp_path):
    """The game page's install window for NTE; ``pick`` is chosen before it is answered."""
    from nadare.backends.direct import NteDirectBackend

    win, cfg, dialogs, starts, answer = sheet
    monkeypatch.setattr(
        NteDirectBackend, "install_choice_sizes", {"uhd": NTE_UHD, "hd": NTE_HD}
    )
    root = tmp_path / "nte"
    cfg.add_profile("nte", backend="direct-nte", title="NTE", install_dir=str(root))
    monkeypatch.setattr(diskspace, "install_space", _REAL_INSTALL_SPACE)
    shown = []

    def execute(dialog):
        dialogs.append(dialog)
        shown.append((_text(dialog), dialog.install_button.isEnabled()))
        for value in run.picks:
            dialog.choice_combo.setCurrentIndex(dialog.choice_combo.findData(value))
            shown.append((_text(dialog), dialog.install_button.isEnabled()))
        return QDialog.DialogCode.Accepted if answer[0] else QDialog.DialogCode.Rejected

    monkeypatch.setattr(QuickInstallDialog, "exec", execute)

    def run(*picks):
        run.picks = picks
        win._current_profile = "nte"
        win._on_game_action("install")
        return shown

    run.root, run.cfg, run.starts, run.answer = root, cfg, starts, answer
    run.dialogs, run.win = dialogs, win
    return run


def test_the_game_page_asks_for_the_edition(nte_sheet):
    """#2829: UHD or HD is picked in the window itself, not in Settings first."""
    shown = nte_sheet("hd")
    combo = nte_sheet.dialogs[0].choice_combo
    assert [combo.itemData(i) for i in range(combo.count())] == ["uhd", "hd"]
    assert "Download: about 80 GiB." in shown[0][0]
    assert "Download: about 66 GiB." in shown[1][0]
    assert "change it in Settings" not in shown[0][0]
    assert nte_sheet.cfg.profile("nte")["nte_edition"] == "hd"
    assert nte_sheet.starts == [("nte", "install")]


def test_the_picked_edition_is_on_disk_before_the_install_starts(nte_sheet):
    nte_sheet("hd")
    assert Config.load(nte_sheet.cfg.path).profile("nte")["nte_edition"] == "hd"


def test_cancel_leaves_the_edition_alone(nte_sheet):
    nte_sheet.answer[0] = False
    nte_sheet("hd")
    assert not nte_sheet.cfg.profile("nte").get("nte_edition")
    assert nte_sheet.starts == []


def test_the_window_starts_on_the_saved_edition(nte_sheet):
    nte_sheet.cfg.profile("nte")["nte_edition"] = "HD"  # read as the backend reads it
    shown = nte_sheet()
    assert nte_sheet.dialogs[0].choice_value == "hd"
    assert "Download: about 66 GiB." in shown[0][0]
    assert nte_sheet.cfg.profile("nte")["nte_edition"] == "HD"  # nothing picked, nothing saved


def test_files_already_here_count_for_their_own_edition_only(nte_sheet, monkeypatch):
    """Files of a broken UHD install are no part of the HD download, nor of its space."""
    client = nte_sheet.root / "Client"
    client.mkdir(parents=True)
    (client / "a.pak").write_bytes(b"x")
    real = diskspace.tree_bytes

    def tree(path, **kw):
        found = real(path, **kw)
        return found * (28 << 30) if found else 0

    monkeypatch.setattr(diskspace, "tree_bytes", tree)
    monkeypatch.setattr(diskspace, "free_bytes", lambda path: 60 << 30)
    _kept(nte_sheet.win, monkeypatch, 28 << 30)
    shown = nte_sheet("hd", "uhd")
    assert "about 52 GiB; 28 GiB is already here." in shown[0][0] and shown[0][1]
    assert "Download: about 66 GiB." in shown[1][0] and "already here" not in shown[1][0]
    assert "60 GiB free" in shown[1][0] and not shown[1][1]  # 66 do not fit in 60
    assert "about 52 GiB; 28 GiB is already here." in shown[2][0] and shown[2][1]
    assert nte_sheet.starts == [("nte", "install")]


def test_an_edition_that_cannot_be_saved_starts_nothing(nte_sheet, monkeypatch):
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))

    def refuse(self):
        raise OSError("read-only")

    monkeypatch.setattr(Config, "save", refuse)
    nte_sheet("hd")
    assert nte_sheet.starts == [] and len(warned) == 1
    assert not nte_sheet.cfg.profile("nte").get("nte_edition")


def test_the_edition_text_says_where_to_switch():
    from nadare.backends.nte_edition import OPTION

    assert "Switch between them in Nadare, not in the game's launcher" in OPTION.help
