# SPDX-License-Identifier: GPL-3.0-or-later
"""Small files are replaced through ``nadare.core.atomicfile.write``.

Hand-rolled temp-file plus rename writers drifted on fsync, cleanup and symlink handling.
Streaming binaries, archives, temporary folders and the hard-link journal claim keep their
special path and are listed with the reason below; small text/JSON writers go through the
shared writer.
"""

from __future__ import annotations

import ast
from pathlib import Path

from nadare.core import atomicfile, directdl, prefixowner

SRC = Path(__file__).resolve().parents[1] / "src"

#: Functions that still own a temp-file-plus-replace path and why they need it.
ALLOWED: dict[tuple[str, str], str] = {
    ("nadare/backends/czn/auth.py", "_write_private"): (
        "standalone sign-in helper runs without the Nadare package; keeps its own private writer"
    ),
    ("nadare/backends/czn/auth.py", "_write_private_bytes"): (
        "standalone sign-in helper runs without the Nadare package; keeps its own private writer"
    ),
    ("nadare/core/atomicfile.py", "write"): "the shared atomic writer itself",
    ("nadare/core/config.py", "save"): (
        "holds the config file lock, keeps the previous copy inside it and uses its own temp sweep"
    ),
    ("nadare/core/directdl.py", "fetch_member"): (
        "streams a large archive member into a .part file before verifying and replacing it"
    ),
    ("nadare/core/directdl.py", "_take_cached_file"): (
        "copies a large downloaded game file from the cache on another drive"
    ),
    ("nadare/core/endfield_shim.py", "_atomic_copy"): "copies a large packaged launcher binary",
    ("nadare/core/importmove.py", "_write_journal"): (
        "the first write claims the shared journal path with a hard link before replacing"
    ),
    ("nadare/core/logview.py", "bundle"): "writes a streamed zip bundle",
    ("nadare/core/logview.py", "diagnostic_bundle"): "writes a streamed diagnostic zip bundle",
    ("nadare/core/nativedll.py", "_copy_if_different"): "copies a large runtime DLL binary",
    ("nadare/core/psoguard.py", "_copy_into"): "copies a large shader cache (about 190 MB)",
    ("nadare/core/railrepo.py", "_download_file"): "downloads a streamed archive file",
    (
        "nadare/core/sevenzip.py",
        "_usable_bundled",
    ): "copies the 7-Zip executable and checks its hash",
    ("nadare/core/umu.py", "_extract_member"): "streams an archive member out of a zip",
    ("nadare/core/vcunpack.py", "_place"): "copies a runtime DLL binary into the prefix",
}


def _is_temp_call(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and call.func.attr in (
        "mkstemp",
        "NamedTemporaryFile",
    )


def _is_replace_call(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in ("replace", "rename"):
        return False
    if isinstance(func.value, ast.Name) and func.value.id == "os":
        return True
    return len(call.args) == 1 and isinstance(func.value, (ast.Name, ast.Call, ast.Attribute))


def _writer_calls(fn: ast.AST) -> tuple[bool, bool]:
    temp = False
    replace = False

    def visit(node: ast.AST) -> None:
        nonlocal temp, replace
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue  # a nested function is checked on its own
            if isinstance(child, ast.Call):
                temp = temp or _is_temp_call(child)
                replace = replace or _is_replace_call(child)
            visit(child)

    visit(fn)
    return temp, replace


def _hand_rolled_writers(src_root: Path) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted((src_root / "nadare").rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            temp, replace = _writer_calls(node)
            if temp and replace:
                found.add((rel, node.name))
    return found


def test_small_file_writers_go_through_the_shared_atomic_writer():
    found = _hand_rolled_writers(SRC)
    unlisted = sorted(found - ALLOWED.keys())
    assert not unlisted, (
        "Hand-rolled temp+rename writers skip fsync, cleanup or symlink rules; use "
        "nadare.core.atomicfile.write(...) or list the function in ALLOWED with its reason: "
        f"{unlisted}"
    )
    stale = sorted(ALLOWED.keys() - found)
    assert not stale, f"remove stale ALLOWED entries: {stale}"


def test_the_scan_catches_the_old_private_writer(tmp_path):
    root = tmp_path / "src"
    pkg = root / "nadare" / "core"
    pkg.mkdir(parents=True)
    (pkg / "cache.py").write_text(
        "import os, tempfile\n"
        "def _write(path, text):\n"
        "    fd, tmp = tempfile.mkstemp()\n"
        "    with os.fdopen(fd, 'w') as fh:\n"
        "        fh.write(text)\n"
        "    os.replace(tmp, path)\n",
        encoding="utf-8",
    )
    assert _hand_rolled_writers(root) == {("nadare/core/cache.py", "_write")}


def test_migrated_small_writers_call_the_shared_writer(tmp_path, monkeypatch):
    from nadare.backends.czn import update as czn_update
    from nadare.backends.czn.backend import CznBackend

    calls: list[Path] = []
    real = atomicfile.write

    def spy(path, data, **kwargs):
        calls.append(Path(path))
        return real(path, data, **kwargs)

    monkeypatch.setattr(atomicfile, "write", spy)

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    CznBackend._write_prefix_markers(prefix, "dwproton-11.0-15")
    assert sorted(calls) == sorted([prefix / ".nadare-prefix", prefix / "czn-runner"])

    calls.clear()
    upf = tmp_path / "upf.json"
    stat = tmp_path / "state" / "stat.json"
    monkeypatch.setattr(czn_update, "UPF", upf)
    monkeypatch.setattr(czn_update, "STAT_CACHE", stat)
    czn_update._write_local_version({"version_no": 56}, 56)
    czn_update._write_stat_cache({"/a": {"md5": "x", "size": 1}})
    assert calls == [upf, stat]

    calls.clear()
    record = tmp_path / "root" / directdl.STATE_DIR / "big.done"
    record.parent.mkdir(parents=True)
    directdl._write_member_list(record, ["a", "b"])
    assert calls == [directdl._member_list_path(record)]

    calls.clear()
    owner_prefix = tmp_path / "owned"
    owner_prefix.mkdir()
    prefixowner.check_and_record(owner_prefix, kind="host", version="0.1.0")
    assert calls == [owner_prefix / prefixowner.RECORD_NAME]

    # Every call kept the shared writer's atomic replacement and left no temp file behind.
    assert not list(prefix.glob(".*.tmp"))
    assert not list(owner_prefix.glob(".*.tmp"))
