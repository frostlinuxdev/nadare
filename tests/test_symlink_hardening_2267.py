# SPDX-License-Identifier: GPL-3.0-or-later
"""Sandbox hardening against symlinks in game-writable folders (#2267)."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from nadare.core import gamelogs, logview

# --- Item 1: gamelogs prefix ancestors and logview O_NOFOLLOW | O_NONBLOCK ---


@pytest.mark.parametrize("link_at", ["drive_c", "pfx", "pfx_drive_c", "users", "appdata"])
def test_gamelogs_ignores_symlinked_prefix_ancestors(tmp_path: Path, link_at: str) -> None:
    outside = tmp_path / "outside"
    target_log = (
        outside
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "S"
        / "G"
        / "Player.log"
    )
    target_log.parent.mkdir(parents=True)
    target_log.write_text("secret=1\n", encoding="utf-8")

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    if link_at == "drive_c":
        (prefix / "drive_c").symlink_to(outside / "drive_c", target_is_directory=True)
    elif link_at == "pfx":
        (prefix / "pfx").symlink_to(outside, target_is_directory=True)
    elif link_at == "pfx_drive_c":
        (prefix / "pfx").mkdir()
        (prefix / "pfx" / "drive_c").symlink_to(outside / "drive_c", target_is_directory=True)
    elif link_at == "users":
        (prefix / "drive_c").mkdir()
        (prefix / "drive_c" / "users").symlink_to(
            outside / "drive_c" / "users", target_is_directory=True
        )
    elif link_at == "appdata":
        user = prefix / "drive_c" / "users" / "steamuser"
        user.mkdir(parents=True)
        (user / "AppData").symlink_to(
            outside / "drive_c" / "users" / "steamuser" / "AppData", target_is_directory=True
        )

    assert gamelogs.find(None, prefix) == []


def test_logview_read_head_and_tail_refuses_symlink_and_fifo(tmp_path: Path) -> None:
    secret = tmp_path / "secret.log"
    secret.write_text("sensitive\n", encoding="utf-8")
    link = tmp_path / "linked.log"
    link.symlink_to(secret)
    assert logview.read_head_and_tail(link) == ""

    fifo = tmp_path / "pipe.log"
    os.mkfifo(fifo)

    def _timeout(_signum: int, _frame: object) -> None:
        raise RuntimeError("blocked opening FIFO")

    prev = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(2)
    try:
        assert logview.read_head_and_tail(fifo) == ""
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev)


def test_gamelogs_and_logview_keep_real_proton_layout_and_regular_logs(tmp_path: Path) -> None:
    real_prefix = tmp_path / "real-prefix"
    log_path = (
        real_prefix
        / "pfx"
        / "drive_c"
        / "users"
        / "steamuser"
        / "AppData"
        / "LocalLow"
        / "Studio"
        / "Game"
        / "Player.log"
    )
    log_path.parent.mkdir(parents=True)
    log_path.write_text("line1\nline2\n", encoding="utf-8")

    # A user-configured symlinked prefix root still works when all prefix-internal dirs are real.
    linked_prefix = tmp_path / "prefix-link"
    linked_prefix.symlink_to(real_prefix, target_is_directory=True)

    found = gamelogs.find(None, linked_prefix)
    assert [item.name for item in found] == ["prefix/AppData/LocalLow/Studio/Game/Player.log"]
    assert logview.read_head_and_tail(found[0].path) == "line1\nline2\n"


# --- Item 2: DirectBackend._tidy_retired_once and leftover state ---


def test_tidy_retired_once_refuses_symlinked_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _backend_helpers import make_context
    from test_1252_auto_tidy import EXTRA

    from nadare.backends import direct
    from nadare.core import directdl as dd
    from nadare.core import kuropatch

    ctx = make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    backend = direct.WutheringWavesBackend(ctx)
    root = backend.install_dir()
    (root / "Client").mkdir(parents=True)
    backend._write_version_file("3.8.0", "wuwa")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leftovers.json").write_text("keep", encoding="utf-8")
    (root / dd.STATE_DIR).symlink_to(outside, target_is_directory=True)
    backend._load_manifest = lambda: dd.Plan(game_tag="wuwa", version="3.8.0", extra=EXTRA)
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(kuropatch, "retired_scan", lambda *a: kuropatch.RetiredScan((), ()))

    backend.check_update()
    assert (outside / "leftovers.json").read_text(encoding="utf-8") == "keep"
    assert not (outside / "tidied-3.8.0").exists()

    with pytest.raises(dd.DirectError, match="symlink"):
        backend._write_leftover_state("3.8.0", ["old.pak"])
    assert (outside / "leftovers.json").read_text(encoding="utf-8") == "keep"

    backend._clear_leftover_state()
    assert (outside / "leftovers.json").read_text(encoding="utf-8") == "keep"


def test_tidy_mark_is_current_refuses_symlink_and_fifo(tmp_path: Path) -> None:
    from _backend_helpers import make_context

    from nadare.backends import direct

    ctx = make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    backend = direct.WutheringWavesBackend(ctx)

    target = tmp_path / "real-mark"
    target.write_text(direct.TIDY_MARK_GENERATION, encoding="utf-8")
    link = tmp_path / "tidied-3.8.0"
    link.symlink_to(target)
    assert backend._tidy_mark_is_current(link) is False

    fifo = tmp_path / "tidied-fifo"
    os.mkfifo(fifo)

    def _timeout(_signum: int, _frame: object) -> None:
        raise RuntimeError("blocked opening FIFO")

    prev = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(2)
    try:
        assert backend._tidy_mark_is_current(fifo) is False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev)


def test_tidy_and_leftover_state_work_with_real_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _backend_helpers import make_context
    from test_1252_auto_tidy import EXTRA

    from nadare.backends import direct
    from nadare.core import directdl as dd
    from nadare.core import kuropatch

    ctx = make_context(tmp_path, "direct-wuwa", {"prefix": str(tmp_path / "pfx")})
    backend = direct.WutheringWavesBackend(ctx)
    root = backend.install_dir()
    (root / "Client").mkdir(parents=True)
    backend._write_version_file("3.8.0", "wuwa")
    backend._load_manifest = lambda: dd.Plan(game_tag="wuwa", version="3.8.0", extra=EXTRA)
    monkeypatch.setattr(backend, "_game_running", lambda: False)
    monkeypatch.setattr(kuropatch, "retired_scan", lambda *a: kuropatch.RetiredScan((), ()))

    backend._write_leftover_state("3.8.0", ["old.pak"])
    assert backend._read_leftover_state() == ["old.pak"]

    backend.check_update()
    mark = root / dd.STATE_DIR / "tidied-3.8.0"
    assert backend._tidy_mark_is_current(mark) is True
    assert backend._read_leftover_state() == []


# --- Item 3: externalpatch state dir and externalops prefix paths ---


def test_external_state_refuses_symlinked_dir_and_file(tmp_path: Path) -> None:
    import json

    from nadare.core import externalpatch

    outside = tmp_path / "outside"
    outside.mkdir()
    payload = json.dumps(
        {
            "cpdd-en": {
                "tag": "v1",
                "exe_sha256": "a" * 64,
                "game_build": None,
                "files": {"f": "b" * 64},
                "marker_sha256": None,
            }
        }
    )
    (outside / externalpatch.STATE_NAME).write_text(payload, encoding="utf-8")
    root = tmp_path / "game"
    root.mkdir()
    (root / externalpatch.STATE_DIR).symlink_to(outside, target_is_directory=True)

    assert externalpatch.load_record(root, "cpdd-en") is None

    rec = externalpatch.ExternalRecord(
        tool_id="cpdd-en", tag="v1", exe_sha256="a" * 64, game_build=None, files={"f": "b" * 64}
    )
    with pytest.raises(externalpatch.ExternalToolError, match="symlink"):
        externalpatch.save_record(root, rec)
    assert (outside / externalpatch.STATE_NAME).read_text(encoding="utf-8") == payload

    with pytest.raises(externalpatch.ExternalToolError, match="symlink"):
        externalpatch.clear_record(root, "cpdd-en")
    assert (outside / externalpatch.STATE_NAME).read_text(encoding="utf-8") == payload

    # Real state dir, but state.json itself is a symlink or FIFO.
    (root / externalpatch.STATE_DIR).unlink()
    state_dir = root / externalpatch.STATE_DIR
    state_dir.mkdir()
    (state_dir / externalpatch.STATE_NAME).symlink_to(outside / externalpatch.STATE_NAME)
    assert externalpatch.load_record(root, "cpdd-en") is None

    (state_dir / externalpatch.STATE_NAME).unlink()
    os.mkfifo(state_dir / externalpatch.STATE_NAME)

    def _timeout(_signum: int, _frame: object) -> None:
        raise RuntimeError("blocked opening state FIFO")

    prev = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(2)
    try:
        assert externalpatch.load_record(root, "cpdd-en") is None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev)


@pytest.mark.parametrize("link_at", ["drive_c", "parent"])
def test_externalops_link_into_prefix_refuses_symlinked_parents(
    tmp_path: Path, link_at: str
) -> None:
    from nadare.core import externalops, externalpatch
    from nadare.core.backends import BackendError

    root = tmp_path / "game"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    if link_at == "drive_c":
        (prefix / "drive_c").symlink_to(outside, target_is_directory=True)
    else:
        (prefix / "drive_c").mkdir()
        (prefix / "drive_c" / "YostarGames").symlink_to(outside, target_is_directory=True)

    backend = type("B", (), {"prefix": lambda self: prefix})()
    with pytest.raises(BackendError, match="symlink"):
        externalops._link_into_prefix(backend, externalpatch.CPDD_EN, root)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("link_at", ["nadare_external", "tool_dir"])
def test_externalops_cli_refuses_symlinked_log_parents(tmp_path: Path, link_at: str) -> None:
    from nadare.core import externalops, externalpatch

    root = tmp_path / "game"
    root.mkdir()
    outside = tmp_path / "outside"
    tool = externalpatch.TORIKUSHIII_EN
    prefix = tmp_path / "prefix"
    prefix.mkdir()

    if link_at == "nadare_external":
        sentinel = outside / tool.id / "status.log"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("keep", encoding="utf-8")
        (prefix / "nadare-external").symlink_to(outside, target_is_directory=True)
    else:
        outside.mkdir()
        sentinel = outside / "status.log"
        sentinel.write_text("keep", encoding="utf-8")
        (prefix / "nadare-external").mkdir()
        (prefix / "nadare-external" / tool.id).symlink_to(outside, target_is_directory=True)

    backend = type("B", (), {"prefix": lambda self: prefix})()
    with pytest.raises(externalpatch.ExternalToolError, match="symlink"):
        externalops._cli(
            backend,
            tool,
            root,
            tmp_path / "patcher.exe",
            "status",
            run_with=lambda _r, _a: 0,
        )
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_externalops_cli_refuses_symlinked_and_fifo_log_file(tmp_path: Path) -> None:
    from nadare.core import externalops, externalpatch

    root = tmp_path / "game"
    root.mkdir()
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    tool = externalpatch.TORIKUSHIII_EN
    outside = tmp_path / "outside.log"
    outside.write_text("status: applied: ok\n", encoding="utf-8")
    backend = type("B", (), {"prefix": lambda self: prefix})()

    def _plant_symlink(_r: object, _a: object) -> int:
        (prefix / "nadare-external" / tool.id / "status.log").symlink_to(outside)
        return 0

    with pytest.raises(externalpatch.ExternalToolError):
        externalops._cli(
            backend, tool, root, tmp_path / "patcher.exe", "status", run_with=_plant_symlink
        )

    def _plant_fifo(_r: object, _a: object) -> int:
        os.mkfifo(prefix / "nadare-external" / tool.id / "status.log")
        return 0

    def _timeout(_signum: int, _frame: object) -> None:
        raise RuntimeError("blocked opening cli log FIFO")

    prev = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(2)
    try:
        with pytest.raises(externalpatch.ExternalToolError):
            externalops._cli(
                backend, tool, root, tmp_path / "patcher.exe", "status", run_with=_plant_fifo
            )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev)


def test_external_state_link_and_cli_work_with_real_parent_dirs(tmp_path: Path) -> None:
    from nadare.core import externalops, externalpatch

    root = tmp_path / "game"
    root.mkdir()
    old_root = tmp_path / "old-game"
    old_root.mkdir()
    prefix = tmp_path / "prefix"
    prefix.mkdir()

    # State save/load/clear round-trip with real .nadare-external.
    rec = externalpatch.ExternalRecord(
        tool_id="cpdd-en", tag="v1", exe_sha256="a" * 64, game_build=None, files={"f": "b" * 64}
    )
    externalpatch.save_record(root, rec)
    assert externalpatch.load_record(root, "cpdd-en") == rec
    externalpatch.clear_record(root, "cpdd-en")
    assert externalpatch.load_record(root, "cpdd-en") is None

    # Legitimate leaf symlink replacement under real parent directories.
    backend = type("B", (), {"prefix": lambda self: prefix})()
    link = prefix / externalpatch.CPDD_EN.prefix_path
    link.parent.mkdir(parents=True)
    link.symlink_to(old_root, target_is_directory=True)
    externalops._link_into_prefix(backend, externalpatch.CPDD_EN, root)
    assert link.is_symlink() and link.resolve() == root.resolve()

    # Normal _cli run writing a real regular status.log under real parent dirs.
    tool = externalpatch.TORIKUSHIII_EN

    def _write_log(_r: object, _a: object) -> int:
        (prefix / "nadare-external" / tool.id / "status.log").write_text(
            "status: applied: ok\n", encoding="utf-8"
        )
        return 0

    code, parsed = externalops._cli(
        backend, tool, root, tmp_path / "patcher.exe", "status", run_with=_write_log
    )
    assert code == 0
    assert parsed.status == "applied"
