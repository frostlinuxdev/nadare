# SPDX-License-Identifier: GPL-3.0-or-later
"""Wine crash lines and environment names survive the run log and the log bundle (#2164).

A backend's output reaches the run log as ``[log] <line>``: :meth:`BackendWorker._note` masks that
whole text and then adds the ``+  6.3s`` timestamp; the bundle copies the run log. The crash-line
exemption of #1724 must hold behind that prefix, and the export a Wine crash names
(``win32u.NtUserSetProcessUIAccessZorder``) and the environment names Wine and the loader print
(``MESA_SHADER_CACHE_DIR``, ``LD_LIBRARY_PATH``) must stay readable.
"""

from __future__ import annotations

import time
import zipfile
from types import SimpleNamespace

import pytest

from nadare.core import events, logview, runlog
from nadare.gui import workers

CALL_FROM = (
    "wine: Call from 00006fffffc06994 to unimplemented function "
    "win32u.NtUserSetProcessUIAccessZorder, aborting"
)
DELAY_LOAD = "err:module:DelayLoadFailureHook failed to delay load shell32.dll.SHGetFolderPathW"
UNHANDLED = (
    "Unhandled exception: unimplemented function shell32.dll.SHGetFolderPathW called in "
    "64-bit code (0x00006fffffc06994)."
)
REGISTERS = " rip:00006fffffc0d957 rsp:000000000011eb90 rbp:000000000011ec40 eflags:00000246"
SHADER_CACHE = (
    "shader cache: replacing host MESA_SHADER_CACHE_DIR with /home/u/.cache/nadare/shaders"
)
LD_PATH = 'Could not find "libxkbcommon.so.0" in LD_LIBRARY_PATH'


def _run_log_text(tmp_path, lines):
    """The run log those lines become, written through the real :class:`runlog.RunLog`."""
    rl = runlog.RunLog("G", "launch", logs_dir=tmp_path / "runlogs")
    rl.open()
    worker = SimpleNamespace(
        _open_log=lambda: rl, _operation="launch", _log_started=time.monotonic()
    )
    for line in lines:
        workers.BackendWorker._note(worker, f"[log] {line}")
    rl.close()
    return rl.path.read_text(encoding="utf-8")


def _bundled(tmp_path, lines):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "G-launch.log").write_text(_run_log_text(tmp_path, lines), encoding="utf-8")
    out = tmp_path / "bundle.zip"
    logview.bundle(["G"], logs, out)
    with zipfile.ZipFile(out) as zf:
        return zf.read("G-launch.log").decode("utf-8")


def test_the_crash_lines_survive_the_run_log_and_the_bundle(tmp_path):
    text = _bundled(tmp_path, [CALL_FROM, DELAY_LOAD, UNHANDLED, REGISTERS])
    for kept in (
        "00006fffffc06994",
        "win32u.NtUserSetProcessUIAccessZorder",
        "shell32.dll.SHGetFolderPathW",
        "00006fffffc0d957",
        "000000000011eb90",
    ):
        assert kept in text
    assert "<16>" not in text and "<30>" not in text


@pytest.mark.parametrize("line", [CALL_FROM, DELAY_LOAD, UNHANDLED, REGISTERS])
def test_a_crash_line_behind_the_run_log_prefix_is_left_whole(line):
    assert events.mask(f"[log] {line}") == f"[log] {line}"


@pytest.mark.parametrize(
    "line",
    [
        "wine: Call from 0000000170001234 to unimplemented function "
        "api-ms-win-core-synch-l1-2-0.dll.WaitOnAddressExample, aborting",
        "0024:err:module:DelayLoadFailureHook failed to delay load "
        "ntdll.dll.RtlGetUnloadEventTraceEx",
    ],
)
def test_a_dotted_module_export_on_a_wine_line_is_kept(line):
    assert events.mask(f"[log] {line}") == f"[log] {line}"


def test_environment_names_survive_the_run_log_and_the_bundle(tmp_path):
    text = _bundled(tmp_path, [SHADER_CACHE, LD_PATH])
    assert "MESA_SHADER_CACHE_DIR" in text
    assert "LD_LIBRARY_PATH" in text


@pytest.mark.parametrize("name", ["MESA_SHADER_CACHE_DIR", "LD_LIBRARY_PATH", "DXVK_STATE_CACHE"])
def test_an_environment_name_keeps_its_name_and_a_secret_value_is_masked(name):
    secret = "aB3dE5fG7hJ9kL1mQ2xZ"
    out = events.mask(f"[log] env: {name}={secret}")
    assert f"{name}=" in out
    assert secret not in out


def test_a_token_behind_the_run_log_prefix_is_still_masked():
    secret = "ghp_aB3dE5fG7hJ9kL1mQ2xZ4cV6bN8"
    out = events.mask(f"[log] wine: Call from 00006fffffc06994 to {secret}")
    assert secret not in out


def test_a_secret_on_an_unimplemented_function_line_outside_the_name_is_still_masked():
    secret = "aB3dE5fG7hJ9kL1mQ2xZ"
    out = events.mask(
        f"[log] wine: Call from 00006fffffc06994 to unimplemented function "
        f"win32u.NtUserSetProcessUIAccessZorder, aborting (session {secret})"
    )
    assert secret not in out
    assert "win32u.NtUserSetProcessUIAccessZorder" in out


def test_an_upper_case_run_without_an_underscore_is_still_masked():
    # Base32 and similar generated values are upper case too; only NAME_WITH_PARTS is a name.
    secret = "JBSWY3DPEHPK3PXPJBSWY3DP"
    assert secret not in events.mask(f"[log] code {secret}")
