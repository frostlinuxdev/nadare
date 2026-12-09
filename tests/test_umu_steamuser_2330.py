# SPDX-License-Identifier: GPL-3.0-or-later
"""umu stops before the program starts when drive_c/users holds a dangling link (#2330).

umu's prefix setup tests ``users/<user>`` and ``users/steamuser`` with ``exists()``, which
follows links: a link to a missing folder reads as absent, and creating it then fails with
FileExistsError. umu logs the traceback and the program (CPDD) never starts, yet Nadare said it
was closed without changing the game files. Nadare now removes such dangling links before a umu
run, and names a umu prefix failure as "could not be started".
"""

from __future__ import annotations

import ast
import os
import pwd
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends import azurpromilia
from nadare.core import protoncmd, runtimewatch, umu, umuprefix
from nadare.core.backends import BackendError

ME = pwd.getpwuid(os.getuid()).pw_name
# Path to umu-launcher 1.4.4's umu/umu_run.py; the source check skips without it.
UMU_RUN = Path(os.environ.get("NADARE_TEST_UMU_RUN", "/nonexistent/umu_run.py"))
FAILURE = "ERROR: [Errno 17] File exists: 'steamuser' -> '/x/prefix/pfx/drive_c/users/someone'"


def _users(prefix: Path) -> Path:
    users = prefix / "pfx" / "drive_c" / "users"
    users.mkdir(parents=True)
    return users


@pytest.mark.parametrize(
    ("name", "target"),
    [(ME, "steamuser"), (ME, "/gone/away"), ("steamuser", ME)],
)
def test_a_dangling_user_link_is_removed(tmp_path, name, target):
    users = _users(tmp_path)
    (users / name).symlink_to(target)
    assert umuprefix.repair_users(tmp_path) == [users / name]
    assert not os.path.lexists(users / name)


def test_real_folders_and_working_links_are_left_alone(tmp_path):
    users = _users(tmp_path)
    (users / "steamuser").mkdir()
    (users / "steamuser" / "save.dat").write_text("x")
    (users / ME).symlink_to("steamuser")
    assert umuprefix.repair_users(tmp_path) == []
    assert (users / ME).is_symlink() and (users / "steamuser" / "save.dat").is_file()


def test_a_prefix_without_users_is_fine(tmp_path):
    assert umuprefix.repair_users(tmp_path / "new") == []


@pytest.mark.skipif(not UMU_RUN.is_file(), reason="umu 1.4.4 source not on this machine")
def test_umus_own_setup_succeeds_after_the_repair(tmp_path):
    tree = ast.parse(UMU_RUN.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "setup_pfx")
    ns = {"Path": Path, "os": os, "getpwuid": pwd.getpwuid}
    exec(compile(ast.Module([fn], []), "setup_pfx", "exec"), ns)
    users = _users(tmp_path)
    (users / ME).symlink_to("steamuser")
    with pytest.raises(FileExistsError):
        ns["setup_pfx"](tmp_path)
    umuprefix.repair_users(tmp_path)
    ns["setup_pfx"](tmp_path)
    assert (users / "steamuser").is_dir() and (users / ME).is_dir()


def test_the_umu_command_repairs_the_prefix_first(tmp_path, monkeypatch):
    users = _users(tmp_path)
    (users / ME).symlink_to("steamuser")
    monkeypatch.setattr(protoncmd, "resolve_umu", lambda *a, **k: "/opt/umu-run")
    monkeypatch.setattr(umu, "prepare_runtime", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(protoncmd.umucheck, "refuse_if_changed", lambda *a, **k: None)
    monkeypatch.setattr(protoncmd.pvlocales, "prepare", lambda *a, **k: {})
    protoncmd.proton_argv(
        ["tool.exe"], proton=tmp_path / "proton", prefix=tmp_path, env={}, emit=lambda e: None
    )
    assert not os.path.lexists(users / ME)


def test_umus_prefix_failure_is_recognised():
    assert umu.is_prefix_failure_line(FAILURE)
    assert umu.is_prefix_failure_line("FileExistsError: [Errno 17] File exists: 'steamuser'")
    assert not umu.is_prefix_failure_line("wine: created the configuration directory")
    watch = runtimewatch.RuntimeWatch()
    watch.feed(FAILURE)
    assert watch.umu_prefix_failed
    assert "drive_c/users" in watch.explain("x")


@pytest.fixture
def azur(tmp_path, monkeypatch):
    cls = azurpromilia.AzurPromiliaBackend
    monkeypatch.setattr(cls, "_ensure_default_runner", lambda self, *, strict: None)
    monkeypatch.setattr(cls, "_wait_for_direct_proton", lambda self, cmd, env: None)
    backend = cls(make_context(tmp_path, azurpromilia.KIND))
    monkeypatch.setattr(backend, "_prefix_command", lambda args: (args, {}))
    return backend


def test_a_tool_umu_could_not_start_is_named_as_such(azur, tmp_path, monkeypatch):
    def fake_stream(cmd, env, on_line=None, **kw):
        on_line("INFO: umu-launcher version 1.4.4")
        on_line(FAILURE)
        return 0  # umu logs the traceback and still exits 0

    monkeypatch.setattr(azurpromilia, "stream", fake_stream)
    with pytest.raises(BackendError) as info:
        azur.run_in_prefix(["CPDD.exe"], tmp_path)
    text = str(info.value)
    assert "could not be started" in text
    assert "closed without" not in text


def test_a_tool_that_ran_still_returns_its_exit_code(azur, tmp_path, monkeypatch):
    monkeypatch.setattr(
        azurpromilia, "stream", lambda cmd, env, on_line=None, **kw: on_line("hello") or 0
    )
    assert azur.run_in_prefix(["CPDD.exe"], tmp_path) == 0
