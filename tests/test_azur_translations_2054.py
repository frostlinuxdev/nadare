# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2054: Azur Promilia's translations from two third-party patchers (CPDD and torikushiii).

torikushiii's patcher ships as a zip on its GitHub releases (checked against the sha256 GitHub
publishes for the asset) and runs headless: ``--cli status|install|restore --game --log``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from nadare.core import externalops
from nadare.core import externalpatch as ep
from nadare.core.backends import BackendError

TORI = ep.TORIKUSHIII_EN
CPDD = ep.CPDD_EN
POOL = "AzurPromiliaJP_Data/.res/raw_base_package/BundleFiles/pool.r"
BOOT = "AzurPromiliaJP_Data/StreamingAssets/.res/static_package/boot.r"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- the language list


def test_the_language_list_is_kept_in_one_place():
    """#2054: CPDD is the main English patch; its other languages are chosen in CPDD.

    Nadare does not list CPDD's languages one by one: CPDD adds languages on its own schedule.
    """
    names = [(t.language, t.tool_id) for t in ep.TRANSLATIONS]
    assert names == [("English", "cpdd-en"), ("English", "torikushiii-en")]
    tool_ids = {tool.id for tool in ep.TOOLS}
    assert all(t.tool_id in tool_ids for t in ep.TRANSLATIONS)


def test_cpdd_is_the_recommended_entry_and_the_one_with_more_languages():
    assert ep.TRANSLATIONS[0].default and ep.TRANSLATIONS[0].more_languages
    assert sum(t.default for t in ep.TRANSLATIONS) == 1
    assert [t.more_languages for t in ep.TRANSLATIONS] == [True, False]
    assert "English" in ep.COMMUNITY_NOTE and "CPDD" in ep.COMMUNITY_NOTE


def test_translations_for_a_game_only_list_its_tools():
    assert ep.translations_for(TORI.kind) == ep.TRANSLATIONS
    assert ep.translations_for("arknights-yostar") == ()


def test_both_tools_are_offered_cpdd_first():
    assert ep.tools_for(TORI.kind) == (CPDD, TORI)


# ---------------------------------------------------------------- torikushiii's releases


def _tori_release(tag: str, *, digest: str | None = "sha256:" + "ab" * 32, url=None, name=None):
    name = name or f"AP-English-Patcher-{tag}.zip"
    url = url or (
        f"https://github.com/torikushiii/AzurPromiliaEnglish/releases/download/{tag}/{name}"
    )
    asset = {"name": name, "browser_download_url": url}
    if digest is not None:
        asset["digest"] = digest
    return {"tag_name": tag, "prerelease": False, "draft": False, "assets": [asset]}


def test_pick_release_takes_the_newest_zip_with_a_published_digest():
    rels = [_tori_release("v1.7.6"), _tori_release("v1.7.7"), _tori_release("v1.7.10")]
    picked = ep.pick_release(rels, TORI)
    assert picked.tag == "v1.7.10"
    assert picked.sha256 == "ab" * 32
    assert picked.exe_url.endswith("/v1.7.10/AP-English-Patcher-v1.7.10.zip")


@pytest.mark.parametrize(
    "bad",
    [
        {"digest": None},
        {"digest": "md5:" + "ab" * 16},
        {"digest": "sha256:xyz"},
        {"url": "https://example.com/AP-English-Patcher-v1.8.0.zip"},
        {"name": "AP-English-Patcher.zip"},
    ],
)
def test_pick_release_skips_a_zip_it_cannot_check(bad):
    rels = [_tori_release("v1.8.0", **bad), _tori_release("v1.7.7")]
    assert ep.pick_release(rels, TORI).tag == "v1.7.7"


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def _fetch(tmp_path, payload: bytes, *, sha: str | None = None):
    release = ep.Release(
        tag="v1.7.7",
        exe_url="https://github.com/torikushiii/AzurPromiliaEnglish/releases/download/v1.7.7/"
        "AP-English-Patcher-v1.7.7.zip",
        sums_url="",
        sha256=sha or _sha(payload),
    )
    downloads = []

    def download_file(url, dest, expected_sha256, **kw):
        downloads.append(url)
        if _sha(payload) != expected_sha256:
            raise ep.download.IntegrityError("mismatch")
        Path(dest).write_bytes(payload)

    def get_text(url):  # no checksum file is read for a zip tool
        raise AssertionError(url)

    exe = ep.fetch_exe(
        TORI, release, tmp_path / "cache", get_text=get_text, download_file=download_file
    )
    return exe, downloads


def test_fetch_exe_unpacks_the_patcher_from_the_checked_zip(tmp_path):
    # One zip: entries carry a 2 s timestamp, so a second _zip() can differ (CI flake 12-01).
    payload = _zip({"AP-English-Patcher.exe": b"MZ tool"})
    exe, downloads = _fetch(tmp_path, payload)
    assert exe.name == "AP-English-Patcher.exe"
    assert exe.read_bytes() == b"MZ tool"
    assert len(downloads) == 1
    again, downloads = _fetch(tmp_path, payload)
    assert again == exe and downloads == []  # the checked zip in the cache is reused


def test_fetch_exe_refuses_a_zip_that_does_not_match_its_digest(tmp_path):
    with pytest.raises(ep.ExternalToolError, match="checksum"):
        _fetch(tmp_path, _zip({"AP-English-Patcher.exe": b"MZ"}), sha="cd" * 32)


def test_fetch_exe_refuses_a_zip_without_the_patcher(tmp_path):
    with pytest.raises(ep.ExternalToolError, match="AP-English-Patcher.exe"):
        _fetch(tmp_path, _zip({"other/AP-English-Patcher.exe": b"MZ", "readme.txt": b"x"}))


# ---------------------------------------------------------------- the patcher's log


def test_parse_cli_log_reads_the_status_and_the_error():
    log = ep.parse_cli_log(
        "patch 1.7.7 for game 1.0.2 (build 3299062)\n"
        "status: wrong_build: This patch is for game 1.0.2 (build 3299062), but the "
        "installed game is build 3310000. Wait for an updated patch.\n"
    )
    assert log.status == "wrong_build"
    assert log.message.startswith("This patch is for game 1.0.2")
    assert log.error == ""
    assert log.patch == "1.7.7"
    failed = ep.parse_cli_log("patch 1.7.7 for game 1.0.2\nerror: The saved original is gone.\n")
    assert failed.status == "" and failed.error == "The saved original is gone."
    assert ep.parse_cli_log("").status == ""


# ---------------------------------------------------------------- the record keeps old files


def test_a_reapply_after_a_repair_keeps_the_files_still_patched(tmp_path):
    """Repair puts back only the boot bundle; the re-run rewrites only it (#2054)."""
    root = tmp_path / "g"
    for rel in (POOL, BOOT):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"jp " + rel.encode())
    tool = dataclasses.replace(CPDD, marker="", scan_paths=("AzurPromiliaJP_Data",))

    def patch_all(args):
        for rel in (POOL, BOOT):
            (root / rel).write_bytes(b"en " + rel.encode())
        return 0

    kw = dict(tag="t", exe_sha256="ab" * 32, consent=True, game_build=None)
    ep.run_tool(tool, root, tmp_path / "x.exe", run_in_prefix=patch_all, **kw)
    (root / BOOT).write_bytes(b"jp " + BOOT.encode())  # Repair
    assert ep.state(root, ep.load_record(root, tool.id)) == "partial"

    def patch_boot(args):
        (root / BOOT).write_bytes(b"en " + BOOT.encode())
        return 0

    record = ep.run_tool(tool, root, tmp_path / "x.exe", run_in_prefix=patch_boot, **kw)
    assert sorted(record.files) == sorted([POOL, BOOT])
    assert ep.state(root, record) == "applied"


# ---------------------------------------------------------------- running it headless


class FakeCtx:
    def __init__(self):
        from nadare.core.events import Cancel

        self.cancel = Cancel()
        self.emit = None


class Game:
    """The patcher, seen from outside: it reads the game, writes its log, edits files."""

    def __init__(self, root: Path, *, kind: str = "stock") -> None:
        self.root = root
        self.kind = kind  # what `status` reports for a game with stock files
        self.error = ""
        self.backups = True
        for rel in (POOL, BOOT):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(b"jp")

    def _patched(self) -> bool:
        return all((self.root / rel).read_bytes() == b"en" for rel in (POOL, BOOT))

    def status(self) -> str:
        if self.kind != "stock":
            return self.kind
        values = {(self.root / rel).read_bytes() for rel in (POOL, BOOT)}
        if not values <= {b"jp", b"en"}:  # bytes it does not know: CPDD's, an update's
            return "unknown"
        return {frozenset({b"jp"}): "stock", frozenset({b"en"}): "patched"}.get(
            frozenset(values), "mixed"
        )

    def __call__(self, args: list[str]) -> tuple[int, str]:
        action = args[args.index("--cli") + 1]
        lines = ["patch 1.7.7 for game 1.0.2 (build 3299062)"]
        if self.error:
            return 1, "\n".join([*lines, f"error: {self.error}"])
        if action == "install" and self.status() in ("stock", "mixed"):
            for rel in (POOL, BOOT):
                (self.root / rel).write_bytes(b"en")
        if action == "restore" and self.status() in ("patched", "mixed"):
            if not self.backups:
                return 1, "\n".join([*lines, "error: The saved original of boot.r is missing."])
            for rel in (POOL, BOOT):
                (self.root / rel).write_bytes(b"jp")
        return 0, "\n".join([*lines, f"status: {self.status()}: words"])


class HeadlessBackend:
    kind = TORI.kind

    def __init__(self, root: Path, game: Game) -> None:
        self.root = root
        self.game = game
        self.ctx = FakeCtx()
        self.ran: list[list[str]] = []
        self.how: list[tuple[bool, tuple]] = []
        self.said: list[str] = []

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(
        self, args: list[str], cwd: Path, *, sandbox: bool = False, read_only=()
    ) -> int:
        self.ran.append(args)
        self.how.append((sandbox, tuple(read_only)))
        code, log = self.game(args)
        win = args[args.index("--log") + 1]
        assert win.startswith("Z:\\")
        Path(win[2:].replace("\\", "/")).write_text(log + "\n", encoding="utf-8")
        return code


@pytest.fixture
def tori(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(externalops.paths, "cache_dir", lambda: tmp_path / "cache")
    root = tmp_path / "game"
    root.mkdir()
    (root / ".nadare-version.json").write_text('{"version": "1.0.2"}')
    return HeadlessBackend(root, Game(root))


def _fakes(tmp_path):
    exe = tmp_path / "dl" / "AP-English-Patcher.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    release = ep.Release(
        tag="v1.7.7", exe_url="https://github.com/a", sums_url="", sha256="ab" * 32
    )
    return dict(fetch_release=lambda t: release, fetch_exe=lambda *a, **k: exe)


def _actions(backend) -> list[str]:
    return [args[args.index("--cli") + 1] for args in backend.ran]


def test_apply_checks_then_installs_headless_and_records(tori, tmp_path):
    record = externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert _actions(tori) == ["status", "install"]
    args = tori.ran[1]
    assert args[0].endswith("AP-English-Patcher.exe")
    assert args[args.index("--game") + 1] == "Z:" + str(tori.root).replace("/", "\\")
    assert sorted(record.files) == sorted([POOL, BOOT])
    assert externalops.status(tori, TORI.id) == "applied"
    assert any("torikushiii" in s and "Japanese" in s for s in tori.said)
    # No game-launcher config and no C: link: the patcher takes any folder.
    assert not (tori.root / "game-launcher-config.json").exists()
    assert not (tori.prefix() / CPDD.prefix_path).exists()


def test_the_patcher_runs_in_the_sandbox_and_logs_where_it_can_write(tori, tmp_path):
    """Sandboxed with no network; the hidden home has no room for its log, the prefix does."""
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    exe = Path(tori.ran[0][0])
    assert tori.how == [(True, (exe,))] * 2
    for args in tori.ran:
        log = Path(args[args.index("--log") + 1][2:].replace("\\", "/"))
        assert log.is_relative_to(tori.prefix())


def test_a_wrong_game_build_says_english_is_not_ready_and_changes_nothing(tori, tmp_path):
    tori.game.kind = "wrong_build"
    with pytest.raises(BackendError, match="not ready for this game version"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert _actions(tori) == ["status"]
    assert (tori.root / POOL).read_bytes() == b"jp"


def test_files_changed_by_something_else_say_what_to_do_in_nadare(tori, tmp_path):
    """The patcher only names "the in-game resource check"; Nadare's Repair does not cover the
    files the game downloads itself, so the player gets the steps from Nadare (#2147)."""
    tori.game.kind = "unknown"
    with pytest.raises(BackendError) as info:
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert str(info.value) == (
        "torikushiii found game text it does not know: the game downloaded new files itself, "
        "or another patcher changed them, and Nadare's Repair does not cover those. Press "
        "Launch, run the game's own resource check, close the game, then choose English "
        "(torikushiii) again. If CPDD's English is still in the game, open CPDD and choose "
        "Restore Japanese instead."
    )
    assert any("words" in line for line in tori.said)  # the patcher's own words, in the log
    assert _actions(tori) == ["status"]


def test_an_install_error_is_shown_in_the_patchers_words(tori, tmp_path):
    real = tori.game.__call__

    def fail_install(args):
        if "install" in args:
            return 1, "patch 1.7.7\nerror: Windows refused to write to the game folder."
        return real(args)

    tori.game = fail_install
    with pytest.raises(BackendError, match="Windows refused to write"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))


def test_apply_when_already_on_runs_no_install(tori, tmp_path):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    tori.ran.clear()
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert _actions(tori) == ["status"]
    assert any("already" in s for s in tori.said)


def test_apply_after_a_repair_fixes_the_partial_patch(tori, tmp_path):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    (tori.root / BOOT).write_bytes(b"jp")  # Verify/Repair put the boot bundle back
    assert externalops.status(tori, TORI.id) == "partial"
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert externalops.status(tori, TORI.id) == "applied"


def test_an_update_or_repair_that_undid_some_files_says_so(tori, tmp_path):
    """The Yostar manifest covers the boot bundle: Repair puts Japanese back there."""
    assert externalops.warn_if_changed(tori) is False  # nothing applied: nothing to say
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    tori.said.clear()
    assert externalops.warn_if_changed(tori) is False
    (tori.root / BOOT).write_bytes(b"jp")
    assert externalops.warn_if_changed(tori) is True
    assert tori.said == [TORI.partial_hint]


def test_restore_runs_headless_and_drops_the_record(tori, tmp_path):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    tori.ran.clear()
    externalops.restore(tori, TORI.id, **_fakes(tmp_path))
    assert _actions(tori) == ["restore"]
    assert (tori.root / POOL).read_bytes() == b"jp"
    assert externalops.status(tori, TORI.id) == "none"
    assert any("Japanese" in s and "back" in s for s in tori.said)


def test_restore_without_backups_points_at_the_games_own_check(tori, tmp_path):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    tori.game.backups = False
    with pytest.raises(BackendError, match="saved original"):
        externalops.restore(tori, TORI.id, **_fakes(tmp_path))
    assert externalops.status(tori, TORI.id) == "applied"


def test_restore_is_refused_for_a_windowed_tool(tori):
    with pytest.raises(BackendError, match="Restore Japanese"):
        externalops.restore(tori, CPDD.id)


def test_switching_from_torikushiii_restores_it_first(tori, tmp_path, monkeypatch):
    externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    tori.ran.clear()
    order = []
    monkeypatch.setattr(ep, "run_tool", lambda *a, **k: order.append("cpdd") or None)
    monkeypatch.setattr(ep, "write_launcher_config", lambda tool, root: None)
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    assert _actions(tori) == ["restore"]
    assert order == ["cpdd"]
    assert ep.load_record(tori.root, TORI.id) is None


def _cpdd_in_place(tori) -> None:
    (tori.root / POOL).write_bytes(b"cpdd")
    ep.save_record(
        tori.root,
        ep.ExternalRecord("cpdd-en", "patcher-v1", "ab" * 32, None, {POOL: _sha(b"cpdd")}),
    )


def _cpdd_window(tori, monkeypatch, what: str) -> list[str]:
    """CPDD's window, faked: the player restores, closes it unchanged, or applies again."""
    opened: list[str] = []
    real = ep.run_tool

    def run_tool(tool, root, exe, **k):
        if tool.id != CPDD.id:
            return real(tool, root, exe, **k)  # torikushiii's install records through it
        opened.append(tool.id)
        record = ep.load_record(root, tool.id)
        if what == "restore":
            (root / POOL).write_bytes(b"jp")
            return None
        if what == "close":
            raise ep.ExternalToolUnchanged("no change", record)
        return record  # applied a language again

    monkeypatch.setattr(ep, "run_tool", run_tool)
    monkeypatch.setattr(ep, "write_launcher_config", lambda tool, root: None)
    return opened


def test_switching_from_cpdd_opens_cpdd_to_restore_then_applies_torikushiii(
    tori, tmp_path, monkeypatch
):
    """#2054: one press, CPDD's window for Restore Japanese."""
    _cpdd_in_place(tori)
    opened = _cpdd_window(tori, monkeypatch, "restore")
    record = externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert opened == [CPDD.id]
    assert "install" in _actions(tori)
    assert record is not None and externalops.status(tori, TORI.id) == "applied"
    assert ep.load_record(tori.root, CPDD.id) is None
    assert any("Restore Japanese" in line for line in tori.said)


def test_torikushiii_is_fetched_before_cpdd_is_opened(tori, tmp_path, monkeypatch):
    _cpdd_in_place(tori)
    opened = _cpdd_window(tori, monkeypatch, "restore")

    def offline(tool):
        raise ep.ReleaseLookupError("GitHub cannot be reached")

    with pytest.raises(BackendError):
        externalops.run(tori, TORI.id, consent=True, fetch_release=offline)
    assert opened == [] and (tori.root / POOL).read_bytes() == b"cpdd"


@pytest.mark.parametrize("what", ["close", "apply"])
def test_cpdd_left_in_place_means_torikushiii_is_not_put_in(tori, tmp_path, monkeypatch, what):
    _cpdd_in_place(tori)
    _cpdd_window(tori, monkeypatch, what)
    with pytest.raises(BackendError, match="Restore Japanese"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert "install" not in _actions(tori)
    assert ep.load_record(tori.root, CPDD.id) is not None


def test_without_a_display_the_patcher_is_not_started(tori, tmp_path, monkeypatch):
    """With no DISPLAY their exe hangs instead of failing (tested 12-01)."""
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(BackendError, match="desktop session"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert tori.ran == []


def test_a_hung_patcher_is_stopped_after_the_time_limit(tori, tmp_path, monkeypatch):
    from nadare.core.events import Cancelled

    monkeypatch.setattr(externalops, "HEADLESS_TIMEOUT", 0.2)

    def hang(args, cwd, **_how):
        tori.ran.append(args)
        import time

        for _ in range(100):
            if tori.ctx.cancel.cancelled:
                raise Cancelled()
            time.sleep(0.02)
        raise AssertionError("the time limit never fired")

    tori.run_in_prefix = hang
    with pytest.raises(BackendError, match="did not finish"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))


# ---------------------------------------------------------------- KiboTL is retired


def test_kibotl_is_retired_whatever_the_version(monkeypatch):
    """#2054: KiboTL is retired; a new KiboTL release does not bring it back."""
    from nadare.core import patchspecs

    assert "Language" in patchspecs.paused(patchspecs.KIBOTL_EN)
    newer = dataclasses.replace(patchspecs.KIBOTL_EN, version="v1.1-3310000")
    assert patchspecs.paused(newer)


def test_applying_a_paused_overlay_is_refused(tmp_path, monkeypatch):
    from nadare.core import patchops, patchspecs

    class B:
        kind = TORI.kind

        def install_dir(self):
            return tmp_path

    monkeypatch.setattr(patchspecs, "refresh", lambda kind: (patchspecs.KIBOTL_EN,))
    with pytest.raises(BackendError, match="no longer"):
        patchops.apply(B(), patchspecs.KIBOTL_EN.id)


# ------------------------------------- CPDD -> torikushiii through the real record keeping
# Neon review3 (12-01): the fakes above replace ``ep.run_tool`` for CPDD and drop every event,
# so the page lines and CPDD's marker logic were never exercised. These run CPDD's window
# through the real ``run_tool`` (marker, record, partial undo) and keep what the page is told.

ASSETS = "AzurPromiliaJP_Data/resources.assets"


class EventCtx(FakeCtx):
    def __init__(self):
        super().__init__()
        self.events = []
        self.emit = self.events.append


class Window:
    """CPDD's window, seen from the game files: what the player does in it before closing."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.does = "restore"
        self.opened = 0

    def apply(self, text: bytes = b"cpdd") -> None:
        (self.root / POOL).write_bytes(text)
        (self.root / ASSETS).write_bytes(text + b" assets")

    def __call__(self) -> None:
        self.opened += 1
        if self.does == "restore":  # Restore Japanese, all of it
            (self.root / POOL).write_bytes(b"jp")
            (self.root / ASSETS).write_bytes(b"jp assets")
        elif self.does == "restore-old-backup":  # puts its 1.0.2 backup over the update's file
            (self.root / POOL).write_bytes(b"jp")
            (self.root / ASSETS).write_bytes(b"jp assets")
        elif self.does == "restore-marker-only":  # its backup of pool.r was gone
            (self.root / ASSETS).write_bytes(b"jp assets")
        elif self.does == "restore-res-only":  # resources.assets is the update's, left alone
            (self.root / POOL).write_bytes(b"jp")
        elif self.does == "apply":  # applied a language again instead
            self.apply(b"french")
        elif self.does == "reapply-crash":  # rewrote pool.r, then died before resources.assets
            (self.root / POOL).write_bytes(b"cpdd 1.0.3")
            return 1
        elif self.does == "reapply-cancel":
            from nadare.core.events import Cancelled

            (self.root / POOL).write_bytes(b"cpdd 1.0.3")
            raise Cancelled()
        elif self.does == "reapply":  # after an update: backs up the new assets, patches both
            (self.root / POOL).write_bytes(b"cpdd 1.0.3")
            (self.root / ASSETS).write_bytes(b"cpdd assets 1.0.3")
        elif self.does == "restore-1.0.3":
            (self.root / POOL).write_bytes(b"jp")
            (self.root / ASSETS).write_bytes(b"jp assets 1.0.3")
        return 0


@pytest.fixture
def switch(tori, monkeypatch):
    """torikushiii's game with CPDD applied by a real, recorded CPDD run."""
    tori.ctx = EventCtx()
    (tori.root / ASSETS).write_bytes(b"jp assets")
    window = Window(tori.root)
    headless = tori.run_in_prefix

    def run_in_prefix(args, cwd, *, on_start=None, sandbox=False, read_only=()):
        if "--cli" in args:
            return headless(args, cwd, sandbox=sandbox, read_only=read_only)
        if on_start is not None:
            on_start()
        return window()

    tori.run_in_prefix = run_in_prefix
    monkeypatch.setattr(ep, "write_launcher_config", lambda tool, root: None)
    ep.run_tool(
        CPDD, tori.root, tori.root / "x.exe", tag="patcher-v1", exe_sha256="ab" * 32,
        run_in_prefix=lambda args: window.apply() or 0, consent=True, game_build=None,
    )
    assert ep.in_place(tori.root) == CPDD
    return window


def _lines(tori, kind):
    return [e.message for e in tori.ctx.events if e.kind == kind]


def test_cpdd_restored_then_torikushiii_goes_in_and_the_page_moves_on(tori, tmp_path, switch):
    record = externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert switch.opened == 1
    assert record is not None and externalops.status(tori, TORI.id) == "applied"
    assert ep.load_record(tori.root, CPDD.id) is None
    steps = _lines(tori, "step")
    cpdd_open = externalops.undo_step(CPDD, TORI)
    assert cpdd_open in steps
    # Once CPDD is closed, the page stops telling the player to choose Restore Japanese.
    after = steps[steps.index(cpdd_open) + 1 :]
    assert after and after[0].startswith(f"{CPDD.short} is closed")
    done = f"English from {TORI.short} is in the game. Press Launch as usual."
    assert _lines(tori, "done") == [done]


def test_no_log_line_claims_cpdd_is_open_before_it_is(tori, tmp_path, switch):
    def no_cpdd(tool):
        if tool.id == CPDD.id:
            raise ep.ReleaseLookupError("GitHub cannot be reached")
        return _fakes(tmp_path)["fetch_release"](tool)

    with pytest.raises(BackendError):
        externalops.run(
            tori, TORI.id, consent=True, fetch_release=no_cpdd,
            fetch_exe=_fakes(tmp_path)["fetch_exe"],
        )
    assert switch.opened == 0
    said = tori.said + _lines(tori, "step")
    assert not any("is open in its own window" in line for line in said)


def test_cpdd_applied_again_is_not_announced_as_done(tori, tmp_path, switch):
    switch.does = "apply"
    with pytest.raises(BackendError, match="Restore Japanese"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert _lines(tori, "done") == []
    assert not any("changed" in line and "game files" in line for line in tori.said)
    assert "install" not in _actions(tori)
    assert ep.in_place(tori.root) == CPDD


def test_cpdd_undoing_only_its_marker_keeps_the_rest_recorded(tori, tmp_path, switch):
    """CPDD put resources.assets back but pool.r still has its text: not off, not stacked."""
    switch.does = "restore-marker-only"
    with pytest.raises(BackendError, match="part"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert "install" not in _actions(tori)
    record = ep.load_record(tori.root, CPDD.id)
    assert record is not None and POOL in record.files
    assert ep.in_place(tori.root) == CPDD
    assert ep.blocking_message(tori.root) is not None  # overlays stay refused too


def test_cpdd_restore_after_an_update_replaced_its_marker_counts_as_off(tori, tmp_path, switch):
    """A game update replaced resources.assets; Restore Japanese then puts back only pool.r."""
    (tori.root / ASSETS).write_bytes(b"jp assets 1.0.3")
    assert ep.state(tori.root, ep.load_record(tori.root, CPDD.id)) == "partial"
    switch.does = "restore-res-only"
    record = externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert record is not None and externalops.status(tori, TORI.id) == "applied"
    assert ep.load_record(tori.root, CPDD.id) is None


def test_cpdd_is_not_opened_when_torikushiii_cannot_patch_this_version(tori, tmp_path, switch):
    """Do not take the player's working CPDD English away for a patch that cannot go in."""
    tori.game.kind = "wrong_build"
    with pytest.raises(BackendError, match="not ready"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert switch.opened == 0
    assert (tori.root / POOL).read_bytes() == b"cpdd"
    assert ep.in_place(tori.root) == CPDD


def test_cpdd_restore_run_alone_after_an_update_is_not_recorded_as_a_translation(
    tori, tmp_path, switch
):
    """Same update case, CPDD opened on its own (Japanese chosen): the page must not say on."""
    (tori.root / ASSETS).write_bytes(b"jp assets 1.0.3")
    switch.does = "restore-res-only"
    assert externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path)) is None
    assert ep.load_record(tori.root, CPDD.id) is None
    assert not any("Translated with" in line for line in _lines(tori, "done"))


def test_offline_cpdd_for_restore_only_does_not_talk_about_translations(tori, tmp_path, switch):
    cache = tmp_path / "cache" / "external" / CPDD.id / "patcher-v1"
    cache.mkdir(parents=True)
    exe = cache / CPDD.exe_asset
    exe.write_bytes(b"MZ cpdd")
    (cache / (CPDD.exe_asset + ".sha256")).write_text(_sha(b"MZ cpdd"))

    def no_cpdd(tool):
        if tool.id == CPDD.id:
            raise ep.ReleaseLookupError("GitHub cannot be reached")
        return _fakes(tmp_path)["fetch_release"](tool)

    externalops.run(
        tori, TORI.id, consent=True, fetch_release=no_cpdd, fetch_exe=_fakes(tmp_path)["fetch_exe"]
    )
    opened = [s for s in _lines(tori, "step") if "Restore Japanese" in s]
    assert opened and "downloaded earlier" in opened[0]
    assert "translations" not in opened[0]


# Neon review4 (12-01): CPDD runs after a game update replaced resources.assets (its marker).


def _updated(tori) -> None:
    (tori.root / ASSETS).write_bytes(b"jp assets 1.0.3")
    assert ep.state(tori.root, ep.load_record(tori.root, CPDD.id)) == "partial"


@pytest.mark.parametrize("how", ["reapply-crash", "reapply-cancel"])
def test_cpdd_dying_mid_reapply_after_an_update_stays_on_record(tori, tmp_path, switch, how):
    from nadare.core.events import Cancelled

    _updated(tori)
    switch.does = how
    with pytest.raises((BackendError, Cancelled)) as err:
        externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    assert "off" not in str(err.value) and "Japanese files are back" not in str(err.value)
    assert ep.in_place(tori.root) == CPDD  # its new pool.r bytes still guard the overlays
    assert POOL in ep.load_record(tori.root, CPDD.id).files


def test_cpdd_dying_mid_first_apply_stays_on_record(tori, tmp_path, switch):
    ep.clear_record(tori.root, CPDD.id)
    (tori.root / POOL).write_bytes(b"jp")
    (tori.root / ASSETS).write_bytes(b"jp assets")
    switch.does = "reapply-crash"
    with pytest.raises(BackendError, match="exited with code 1 after changing"):
        externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    assert ep.in_place(tori.root) == CPDD


def test_cpdd_reapplied_after_an_update_then_restored_is_off(tori, tmp_path, switch):
    _updated(tori)
    switch.does = "reapply"
    record = externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    assert record is not None and ep.state(tori.root, record) == "applied"
    assert record.marker_sha256 == _sha(b"jp assets 1.0.3")  # the update's original, not 1.0.2's
    switch.does = "restore-1.0.3"
    assert externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path)) is None
    assert ep.load_record(tori.root, CPDD.id) is None


def test_reapplied_after_an_update_then_switching_to_torikushiii_works(tori, tmp_path, switch):
    _updated(tori)
    switch.does = "reapply"
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    switch.does = "restore-1.0.3"
    assert externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path)) is not None
    assert externalops.status(tori, TORI.id) == "applied"


def test_one_file_left_reads_as_one_file(tori, tmp_path, switch):
    switch.does = "restore-marker-only"
    with pytest.raises(BackendError, match=r"1 game file still has"):
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))


def test_restore_after_an_update_that_puts_back_the_old_backup_is_off(tori, tmp_path, switch):
    # Neon review5 (12-01): CPDD may restore its pre-update resources.assets backup.
    _updated(tori)
    switch.does = "restore-old-backup"
    assert externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path)) is None
    assert ep.load_record(tori.root, CPDD.id) is None


# Neon review6 (12-01): unclean runs are never "applied"; older pre-patch markers are kept;
# one deleted file does not drop the others from the record.


def _run_cpdd(tori, fn):
    return ep.run_tool(
        CPDD,
        tori.root,
        tori.root / "x.exe",
        tag="patcher-v1",
        exe_sha256="ab" * 32,
        run_in_prefix=fn,
        consent=True,
        game_build=None,
    )


def test_cpdd_crashing_after_its_marker_on_a_first_apply_is_partial(tori, switch):
    ep.clear_record(tori.root, CPDD.id)
    (tori.root / POOL).write_bytes(b"jp")
    (tori.root / ASSETS).write_bytes(b"jp assets")

    def crash(args):
        (tori.root / ASSETS).write_bytes(b"cpdd assets")
        return 1

    with pytest.raises(ep.ExternalToolError, match="exited with code 1 after changing"):
        _run_cpdd(tori, crash)
    assert ep.state(tori.root, ep.load_record(tori.root, CPDD.id)) == "partial"


@pytest.mark.parametrize("how", ["crash", "cancel"])
def test_cpdd_dying_during_a_language_change_is_partial(tori, switch, how):
    from nadare.core.events import Cancelled

    def change(args):
        (tori.root / POOL).write_bytes(b"french")
        if how == "cancel":
            raise Cancelled()
        return 1

    with pytest.raises((ep.ExternalToolError, Cancelled)):
        _run_cpdd(tori, change)
    record = ep.load_record(tori.root, CPDD.id)
    assert ep.state(tori.root, record) == "partial"
    assert record.files[POOL] == _sha(b"french")


def test_restore_of_the_old_backup_after_an_update_and_a_reapply_is_off(tori, tmp_path, switch):
    # CPDD may keep its first (1.0.2) backup when it patches 1.0.3, and restore that one.
    _updated(tori)
    switch.does = "reapply"
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    switch.does = "restore-old-backup"
    assert externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path)) is None
    assert ep.load_record(tori.root, CPDD.id) is None


def test_old_pre_patch_markers_survive_a_save_and_load(tori, tmp_path, switch):
    _updated(tori)
    switch.does = "reapply"
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    record = ep.load_record(tori.root, CPDD.id)
    assert record.marker_sha256 == _sha(b"jp assets 1.0.3")
    assert record.earlier_markers == (_sha(b"jp assets"),)


def test_a_deleted_file_does_not_drop_the_others_from_the_record(tori, switch):
    (tori.root / BOOT).parent.mkdir(parents=True, exist_ok=True)

    def apply_three(args):
        (tori.root / POOL).write_bytes(b"cpdd2")
        (tori.root / BOOT).write_bytes(b"cpdd2 boot")
        (tori.root / ASSETS).write_bytes(b"cpdd2 assets")
        return 0

    assert set(_run_cpdd(tori, apply_three).files) >= {POOL, BOOT, ASSETS}

    def change(args):
        (tori.root / ASSETS).write_bytes(b"cpdd3 assets")
        (tori.root / BOOT).unlink()
        return 0

    record = _run_cpdd(tori, change)
    assert record.files.get(POOL) == _sha(b"cpdd2")
    assert BOOT not in record.files
    assert ep.state(tori.root, record) == "applied"


# Neon review7 (12-01): markers survive a full update and a partial undo; load keeps 4 valid ones.


def test_restore_of_the_old_backup_after_a_full_update_and_a_reapply_is_off(tori, tmp_path, switch):
    (tori.root / POOL).write_bytes(b"jp 1.0.3")  # the update replaced every file CPDD had patched
    (tori.root / ASSETS).write_bytes(b"jp assets 1.0.3")
    assert ep.state(tori.root, ep.load_record(tori.root, CPDD.id)) == "undone"
    switch.does = "reapply"
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    assert ep.load_record(tori.root, CPDD.id).earlier_markers == (_sha(b"jp assets"),)
    switch.does = "restore-old-backup"
    assert externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path)) is None
    assert ep.load_record(tori.root, CPDD.id) is None


def test_a_partial_undo_keeps_every_pre_patch_marker(tori, tmp_path, switch):
    _updated(tori)
    switch.does = "reapply"
    externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    switch.does = "restore-marker-only"  # puts the 1.0.2 assets back, pool.r stays CPDD's
    with pytest.raises(BackendError, match="1 game file still has"):
        externalops.run(tori, CPDD.id, consent=True, **_fakes(tmp_path))
    record = ep.load_record(tori.root, CPDD.id)
    assert record.marker_sha256 is None
    assert set(record.earlier_markers) == {_sha(b"jp assets"), _sha(b"jp assets 1.0.3")}


def test_load_keeps_four_valid_earlier_markers(tori, switch):
    record = ep.load_record(tori.root, CPDD.id)
    good = tuple(_sha(bytes([n])) for n in range(6))
    ep.save_record(tori.root, dataclasses.replace(record, earlier_markers=("bad", 7, *good)))
    assert ep.load_record(tori.root, CPDD.id).earlier_markers == good[:4]


class _CrashingGame(Game):
    def __call__(self, args):
        if args[args.index("--cli") + 1] == "install":
            return 1, ""
        return super().__call__(args)


def test_the_last_good_torikushiii_crashing_blames_the_setup_2327(tori, tmp_path):
    cache = tmp_path / "cache" / "external" / TORI.id
    ep.save_history(TORI, cache, ep.ToolHistory(last_good="v1.7.7"))
    tori.game = _CrashingGame(tori.root)
    with pytest.raises(BackendError) as info:
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert "1.7.7 started here before" in str(info.value)
    history = ep.load_history(TORI, cache)
    assert history.bad == {} and history.last_good == "v1.7.7"


def test_a_torikushiii_crash_with_no_good_run_is_still_recorded_2327(tori, tmp_path):
    cache = tmp_path / "cache" / "external" / TORI.id
    tori.game = _CrashingGame(tori.root)
    with pytest.raises(BackendError) as info:
        externalops.run(tori, TORI.id, consent=True, **_fakes(tmp_path))
    assert "crashed at start" in str(info.value)
    assert set(ep.load_history(TORI, cache).bad) == {"v1.7.7"}
