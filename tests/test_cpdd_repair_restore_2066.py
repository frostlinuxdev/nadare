# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2066: undoing CPDD via Nadare's Repair machinery when switching to torikushiii."""

from __future__ import annotations

import hashlib
import http.server
import io
import socketserver
import threading
import zipfile
from pathlib import Path

import pytest
from _backend_helpers import make_context

from nadare.backends.azurpromilia import AzurPromiliaBackend
from nadare.core import directdl, externalops, yostar
from nadare.core import externalpatch as ep
from nadare.core.backends import BackendError
from nadare.core.events import Cancel, Event

CPDD = ep.CPDD_EN
TORI = ep.TORIKUSHIII_EN
POOL = "AzurPromiliaJP_Data/.res/raw_base_package/BundleFiles/pool.r"
BOOT = "AzurPromiliaJP_Data/StreamingAssets/.res/static_package/boot.r"
ASSETS = "AzurPromiliaJP_Data/resources.assets"
CREATED = "AzurPromiliaJP_Data/.res/cpdd_extra.r"
UNLISTED = "AzurPromiliaJP_Data/.res/runtime_downloaded.r"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


class _FakeCtx:
    def __init__(self) -> None:
        self.cancel = Cancel()
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)


class _ToriSim:
    """Minimal headless torikushiii simulator for offline switch tests."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def status(self) -> str:
        values = {(self.root / rel).read_bytes() for rel in (POOL, BOOT)}
        if not values <= {b"jp-pool", b"jp-boot", b"en"}:
            return "unknown"
        if all((self.root / rel).read_bytes() == b"en" for rel in (POOL, BOOT)):
            return "patched"
        if (self.root / POOL).read_bytes() == b"jp-pool" and (
            self.root / BOOT
        ).read_bytes() == b"jp-boot":
            return "stock"
        return "mixed"

    def __call__(self, args: list[str]) -> tuple[int, str]:
        action = args[args.index("--cli") + 1]
        lines = ["patch 1.7.7 for game 1.0.2 (build 3299062)"]
        if action == "install" and self.status() in ("stock", "mixed"):
            for rel in (POOL, BOOT):
                (self.root / rel).write_bytes(b"en")
        elif action == "restore" and self.status() in ("patched", "mixed"):
            (self.root / POOL).write_bytes(b"jp-pool")
            (self.root / BOOT).write_bytes(b"jp-boot")
        st = self.status()
        return 0, "\n".join([*lines, f"status: {st}: {st}"])


class _FakeRepairBackend:
    """Fake Azur Promilia backend with plan() + repair_files() + torikushiii runner."""

    kind = TORI.kind

    def __init__(
        self,
        root: Path,
        prefix: Path,
        originals: dict[str, bytes],
        *,
        plan_error: str = "",
        repair_error: str = "",
        repair_overrides: dict[str, bytes] | None = None,
    ) -> None:
        self.root = root
        self._prefix = prefix
        self.originals = dict(originals)
        self.plan_error = plan_error
        self.repair_error = repair_error
        self.repair_overrides = dict(repair_overrides or {})
        self.ctx = _FakeCtx()
        self.said: list[str] = []
        self.ran: list[list[str]] = []
        self.repaired_paths: list[list[str]] = []
        self.game = _ToriSim(root)
        self.cpdd_opened = 0

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self._prefix

    def info(self, text: str) -> None:
        self.said.append(text)

    def plan(self) -> directdl.Plan:
        if self.plan_error:
            raise BackendError(self.plan_error)
        return directdl.Plan(
            game_tag="AZUPRO_JP",
            version="1.0.2",
            files=tuple(
                directdl.RemoteFile(
                    path=rel,
                    url=f"http://127.0.0.1/{rel}",
                    size=len(data),
                    crc64=yostar.crc64(data),
                )
                for rel, data in sorted(self.originals.items())
            ),
            exe="AzurPromiliaJP.exe",
        )

    def repair_files(
        self, rel_paths: list[str] | tuple[str, ...], *, plan: directdl.Plan | None = None
    ) -> dict[str, int]:
        paths_list = list(rel_paths)
        self.repaired_paths.append(paths_list)
        if self.repair_error:
            raise BackendError(self.repair_error)
        for rel in paths_list:
            data = self.repair_overrides.get(rel, self.originals[rel])
            dest = self.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        return {"downloaded": len(paths_list), "skipped": 0}

    def run_in_prefix(self, args: list[str], cwd: Path, **_how) -> int:
        self.ran.append(list(args))
        if "--cli" in args:
            log_wine = args[args.index("--log") + 1]
            log_path = Path(log_wine.removeprefix("Z:").replace("\\", "/"))
            code, text = self.game(args)
            log_path.write_text(text, encoding="utf-8")
            return code
        # CPDD windowed fallback: simulates user clicking Restore Japanese.
        self.cpdd_opened += 1
        for rel, data in self.originals.items():
            (self.root / rel).write_bytes(data)
        for extra in (CREATED, UNLISTED):
            (self.root / extra).unlink(missing_ok=True)
        return 0


def _make_fakes(tmp_path: Path):
    cache_root = tmp_path / "cache"
    cache_root.mkdir(exist_ok=True)
    tori_zip = _zip({TORI.exe_asset: b"MZ tori"})
    cpdd_exe = b"MZ cpdd"

    def fetch_release(tool: ep.ExternalTool) -> ep.Release:
        if tool.id == TORI.id:
            return ep.Release(
                tag="v1.7.7",
                exe_url=f"https://github.com/{tool.repo}/releases/download/v1.7.7/"
                "AP-English-Patcher-v1.7.7.zip",
                sums_url="",
                sha256=_sha(tori_zip),
            )
        return ep.Release(
            tag="patcher-v1",
            exe_url=f"https://github.com/{tool.repo}/releases/download/patcher-v1/{tool.exe_asset}",
            sums_url=f"https://github.com/{tool.repo}/releases/download/patcher-v1/{tool.sums_asset}",
        )

    def fetch_exe(tool: ep.ExternalTool, release: ep.Release, cache_dir: Path, **_kw) -> Path:
        dest = cache_dir / release.tag / tool.exe_asset
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"MZ tori" if tool.id == TORI.id else cpdd_exe)
        return dest

    return {"fetch_release": fetch_release, "fetch_exe": fetch_exe}


def _setup_game(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    originals: dict[str, bytes] | None = None,
    plan_error: str = "",
    repair_error: str = "",
    repair_overrides: dict[str, bytes] | None = None,
) -> _FakeRepairBackend:
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(externalops.paths, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(ep, "write_launcher_config", lambda tool, root: None)
    root = tmp_path / "game"
    prefix = tmp_path / "prefix"
    root.mkdir()
    prefix.mkdir()
    orig = originals or {
        POOL: b"jp-pool",
        BOOT: b"jp-boot",
        ASSETS: b"jp-assets",
    }
    for rel, data in orig.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return _FakeRepairBackend(
        root,
        prefix,
        orig,
        plan_error=plan_error,
        repair_error=repair_error,
        repair_overrides=repair_overrides,
    )


def _apply_cpdd(
    backend: _FakeRepairBackend,
    *,
    patch_files: dict[str, bytes] | None = None,
    create_files: dict[str, bytes] | None = None,
    earlier_markers: tuple[str, ...] = (),
) -> ep.ExternalRecord:
    """Run CPDD through externalpatch.run_tool so the record is realistic (including created)."""
    patches = patch_files or {
        POOL: b"cpdd-pool",
        ASSETS: b"cpdd-assets",
    }
    creates = create_files or {}
    exe = backend.root.parent / "cpdd.exe"
    exe.write_bytes(b"MZ cpdd")

    def fake_cpdd(_args: list[str]) -> int:
        for rel, data in {**patches, **creates}.items():
            dest = backend.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        return 0

    record = ep.run_tool(
        CPDD,
        backend.root,
        exe,
        tag="patcher-v1",
        exe_sha256=_sha(b"MZ cpdd"),
        run_in_prefix=fake_cpdd,
        consent=True,
        game_build="1.0.2",
    )
    assert record is not None
    if earlier_markers:
        import dataclasses

        record = dataclasses.replace(record, earlier_markers=earlier_markers)
        ep.save_record(backend.root, record)
    return record


# ---------------------------------------------------------------- record created files


def test_run_tool_records_created_files_and_persists_them(tmp_path):
    root = tmp_path / "g"
    for rel, data in ((POOL, b"jp-pool"), (ASSETS, b"jp-assets")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    exe = tmp_path / "cpdd.exe"
    exe.write_bytes(b"MZ")

    def fake_cpdd(_args: list[str]) -> int:
        (root / POOL).write_bytes(b"cpdd-pool")
        (root / ASSETS).write_bytes(b"cpdd-assets")
        (root / CREATED).write_bytes(b"cpdd-new")
        return 0

    record = ep.run_tool(
        CPDD,
        root,
        exe,
        tag="patcher-v1",
        exe_sha256=_sha(b"MZ"),
        run_in_prefix=fake_cpdd,
        consent=True,
        game_build="1.0.2",
    )
    assert record is not None
    assert record.created == (CREATED,)
    loaded = ep.load_record(root, CPDD.id)
    assert loaded is not None and loaded.created == (CREATED,)


def test_run_tool_preserves_created_files_across_rerun(tmp_path):
    root = tmp_path / "g"
    for rel, data in ((POOL, b"jp-pool"), (ASSETS, b"jp-assets")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    exe = tmp_path / "cpdd.exe"
    exe.write_bytes(b"MZ")

    def first_run(_args: list[str]) -> int:
        (root / POOL).write_bytes(b"cpdd-pool-1")
        (root / ASSETS).write_bytes(b"cpdd-assets-1")
        (root / CREATED).write_bytes(b"cpdd-new-1")
        return 0

    ep.run_tool(
        CPDD,
        root,
        exe,
        tag="patcher-v1",
        exe_sha256=_sha(b"MZ"),
        run_in_prefix=first_run,
        consent=True,
        game_build="1.0.2",
    )

    def second_run(_args: list[str]) -> int:
        (root / POOL).write_bytes(b"cpdd-pool-2")
        return 0

    record = ep.run_tool(
        CPDD,
        root,
        exe,
        tag="patcher-v1",
        exe_sha256=_sha(b"MZ"),
        run_in_prefix=second_run,
        consent=True,
        game_build="1.0.2",
    )
    assert record is not None
    assert record.created == (CREATED,)


def test_plan_error_falls_back_to_cpdd_window_and_logs_why(tmp_path, monkeypatch):
    backend = _setup_game(tmp_path, monkeypatch, plan_error="manifest index is turned off")
    _apply_cpdd(backend)

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 1
    assert backend.repaired_paths == []
    assert any("manifest index is turned off" in line for line in backend.said)
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None


# ---------------------------------------------------------------- switch without CPDD window


def test_switch_with_all_files_restorable_opens_no_cpdd_window_and_applies_torikushiii(
    tmp_path, monkeypatch
):
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend)
    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 0
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None
    assert (backend.root / ASSETS).read_bytes() == b"jp-assets"
    assert (backend.root / POOL).read_bytes() == b"en"
    assert (backend.root / BOOT).read_bytes() == b"en"
    # Exactly the CPDD-recorded manifest files were re-fetched (not unrelated BOOT).
    assert len(backend.repaired_paths) == 1
    assert set(backend.repaired_paths[0]) == {POOL, ASSETS}


def test_switch_deletes_file_recorded_as_created(tmp_path, monkeypatch):
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})
    assert (backend.root / CREATED).is_file()

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 0
    assert not (backend.root / CREATED).exists()
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None


def test_switch_accepts_earlier_marker_after_restore(tmp_path, monkeypatch):
    old_marker = b"jp-assets-1.0.1"
    backend = _setup_game(
        tmp_path,
        monkeypatch,
        repair_overrides={ASSETS: old_marker},
    )
    _apply_cpdd(backend, earlier_markers=(_sha(old_marker),))

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 0
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None


def test_marker_mismatch_after_restore_refuses_and_keeps_record_and_created_files(
    tmp_path, monkeypatch
):
    backend = _setup_game(
        tmp_path,
        monkeypatch,
        repair_overrides={ASSETS: b"unexpected-new-version-assets"},
    )
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})

    with pytest.raises(BackendError, match="marker"):
        externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 0
    assert ep.load_record(backend.root, CPDD.id) is not None
    assert (backend.root / CREATED).is_file()
    assert externalops.status(backend, TORI.id) == "none"


def test_restore_download_failure_refuses_keeps_record_and_does_not_delete_created_files(
    tmp_path, monkeypatch
):
    backend = _setup_game(
        tmp_path,
        monkeypatch,
        repair_error="network timeout while downloading pool.r",
    )
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})

    with pytest.raises(BackendError, match="network timeout"):
        externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 0
    assert ep.load_record(backend.root, CPDD.id) is not None
    assert (backend.root / CREATED).is_file()
    assert externalops.status(backend, TORI.id) == "none"


def test_unlisted_modified_file_falls_back_to_cpdd_window_and_logs_why(tmp_path, monkeypatch):
    backend = _setup_game(tmp_path, monkeypatch)
    # File existed before CPDD ran (so NOT created), and is NOT in the publisher manifest.
    unlisted = backend.root / UNLISTED
    unlisted.parent.mkdir(parents=True, exist_ok=True)
    unlisted.write_bytes(b"runtime-jp")
    _apply_cpdd(
        backend,
        patch_files={POOL: b"cpdd-pool", ASSETS: b"cpdd-assets", UNLISTED: b"cpdd-runtime"},
    )

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 1
    assert backend.repaired_paths == []
    assert any(UNLISTED in line or "not in the game's file list" in line for line in backend.said)
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None


def test_unlisted_file_without_created_flag_in_legacy_record_falls_back_to_window(
    tmp_path, monkeypatch
):
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})
    # Simulate an older state.json saved before `created` was tracked.
    import dataclasses

    old_rec = ep.load_record(backend.root, CPDD.id)
    assert old_rec is not None
    ep.save_record(backend.root, dataclasses.replace(old_rec, created=()))

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert backend.cpdd_opened == 1
    assert backend.repaired_paths == []
    assert record is not None and externalops.status(backend, TORI.id) == "applied"


def test_standalone_restore_of_cpdd_restores_without_window_when_all_files_restorable(
    tmp_path, monkeypatch
):
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})

    externalops.restore(backend, CPDD.id)

    assert backend.cpdd_opened == 0
    assert (backend.root / POOL).read_bytes() == b"jp-pool"
    assert (backend.root / ASSETS).read_bytes() == b"jp-assets"
    assert not (backend.root / CREATED).exists()
    assert ep.load_record(backend.root, CPDD.id) is None


@pytest.mark.parametrize("changed", [False, True])
def test_a_second_undo_deletes_the_added_file_the_first_could_not(tmp_path, monkeypatch, changed):
    """#2669: the marker is the original again after the first try, but the undo is not done."""
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend, create_files={CREATED: b"cpdd-extra"})
    added = backend.root / CREATED
    real = Path.unlink

    def refuse(self, missing_ok=False):
        if self == added:
            raise PermissionError(13, "Permission denied")
        return real(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        for _try in range(2):
            with pytest.raises(BackendError, match="Could not remove"):
                externalops.restore(backend, CPDD.id)
            assert ep.load_record(backend.root, CPDD.id) is not None

    if changed:
        added.write_bytes(b"the player's own file")
    externalops.restore(backend, CPDD.id)

    assert added.exists() is changed
    assert ep.load_record(backend.root, CPDD.id) is None


# ------------------------------------------------------------ real AzurPromiliaBackend.repair_files


def test_azur_promilia_backend_repair_files_reuses_directdl_for_exact_paths(tmp_path):
    """Real AzurPromiliaBackend.repair_files re-fetches only the requested paths via directdl."""
    serve_dir = tmp_path / "cdn"
    files = {
        POOL: b"original-pool-bytes",
        BOOT: b"original-boot-bytes",
        ASSETS: b"original-assets-bytes",
    }
    for rel, data in files.items():
        p = serve_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    requested: list[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(serve_dir), **kwargs)

        def do_GET(self):
            requested.append(self.path.lstrip("/"))
            super().do_GET()

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        root = tmp_path / "install"
        prefix = tmp_path / "prefix"
        root.mkdir()
        prefix.mkdir()
        # Write patched POOL and ASSETS, and a modified BOOT we must NOT touch.
        for rel, data in (
            (POOL, b"cpdd-pool"),
            (ASSETS, b"cpdd-assets"),
            (BOOT, b"untouched-boot"),
        ):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        manifest_path = tmp_path / "manifest.json"
        import json

        manifest_path.write_text(
            json.dumps(
                {
                    "game_tag": "AZUPRO_JP",
                    "version": "1.0.2",
                    "base_url": f"http://127.0.0.1:{port}",
                    "files": [
                        {
                            "path": rel,
                            "size": len(data),
                            "crc64": f"{yostar.crc64(data):016x}",
                        }
                        for rel, data in sorted(files.items())
                    ],
                }
            ),
            encoding="utf-8",
        )

        ctx = make_context(
            tmp_path,
            AzurPromiliaBackend.kind,
            {
                "install_dir": str(root),
                "prefix": str(prefix),
                "manifest_file": str(manifest_path),
            },
        )
        backend = AzurPromiliaBackend(ctx)
        backend.repair_files([POOL, ASSETS])

        assert (root / POOL).read_bytes() == files[POOL]
        assert (root / ASSETS).read_bytes() == files[ASSETS]
        assert (root / BOOT).read_bytes() == b"untouched-boot"
        assert set(requested) == {POOL, ASSETS}
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------- files the tool deleted (not recorded)


def test_restore_refetches_listed_files_missing_under_the_tool_folders(tmp_path, monkeypatch):
    """A file under CPDD's folders that is gone is re-fetched too: deletions are not recorded."""
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend)
    (backend.root / BOOT).unlink()  # CPDD (or anything) removed a listed file

    externalops.restore(backend, CPDD.id)

    assert backend.cpdd_opened == 0
    assert set(backend.repaired_paths[0]) == {POOL, ASSETS, BOOT}
    assert (backend.root / BOOT).read_bytes() == b"jp-boot"
    assert ep.load_record(backend.root, CPDD.id) is None


def test_missing_listed_file_outside_the_tool_folders_is_left_to_repair(tmp_path, monkeypatch):
    """Only CPDD's own folders are checked; elsewhere a missing file is Repair's job."""
    other = "AzurPromiliaJP_Data/Managed/Assembly-CSharp.dll"
    originals = {POOL: b"jp-pool", BOOT: b"jp-boot", ASSETS: b"jp-assets", other: b"dll"}
    backend = _setup_game(tmp_path, monkeypatch, originals=originals)
    _apply_cpdd(backend)
    (backend.root / other).unlink()

    externalops.restore(backend, CPDD.id)

    assert other not in backend.repaired_paths[0]


def test_cpdd_text_left_after_the_repair_undo_opens_cpdd_in_the_same_press(
    tmp_path, monkeypatch
):
    """A file CPDD changed that its record never listed (e.g. one the game downloaded itself)
    keeps CPDD's text after the Repair undo; torikushiii then finds text it does not know.
    The same press opens CPDD for Restore Japanese and then puts torikushiii in (#2149)."""
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend)
    (backend.root / BOOT).write_bytes(b"cpdd-boot")  # CPDD's, not on Nadare's record

    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))

    assert len(backend.repaired_paths) == 1  # the Repair undo ran first
    assert backend.cpdd_opened == 1  # then CPDD's own Restore Japanese
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert (backend.root / BOOT).read_bytes() == b"en"
    assert ep.load_record(backend.root, CPDD.id) is None


def _leftover_case(tmp_path, monkeypatch, window):
    backend = _setup_game(tmp_path, monkeypatch)
    _apply_cpdd(backend, earlier_markers=(_sha(b"jp-assets-1.0.1"),))
    (backend.root / BOOT).write_bytes(b"cpdd-boot")  # CPDD's, not on Nadare's record
    real = backend.run_in_prefix

    def run_in_prefix(args, cwd, **how):
        if "--cli" in args:
            return real(args, cwd, **how)
        backend.cpdd_opened += 1
        window(backend)
        return 0

    backend.run_in_prefix = run_in_prefix
    return backend


def test_cpdd_restoring_its_older_backup_in_the_same_press_is_an_undo(tmp_path, monkeypatch):
    """CPDD's Restore Japanese puts back its own backup of the marker from before a game
    update: the record's earlier markers must still be known when the window opens (#2149)."""

    def restore_old_backup(b):
        (b.root / BOOT).write_bytes(b"jp-boot")
        (b.root / ASSETS).write_bytes(b"jp-assets-1.0.1")

    backend = _leftover_case(tmp_path, monkeypatch, restore_old_backup)
    record = externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))
    assert backend.cpdd_opened == 1
    assert record is not None and externalops.status(backend, TORI.id) == "applied"
    assert ep.load_record(backend.root, CPDD.id) is None


def test_cpdd_closed_unchanged_in_the_same_press_says_what_to_do(tmp_path, monkeypatch):
    """No claim that the Japanese text is back, and the player is told how to finish (#2149)."""
    backend = _leftover_case(tmp_path, monkeypatch, lambda b: None)
    with pytest.raises(BackendError, match="still in some game files"):
        externalops.run(backend, TORI.id, consent=True, **_make_fakes(tmp_path))
    assert backend.cpdd_opened == 1
    steps = [e.message for e in backend.ctx.events if e.kind == "step"]
    assert not any("Japanese text is back. Putting in" in m and "is closed" in m for m in steps)


def test_azur_promilia_backend_repair_files_refuses_a_path_not_in_the_manifest(tmp_path):
    """A path the game's file list does not have is refused before anything is fetched (#2066)."""
    import json

    root = tmp_path / "install"
    prefix = tmp_path / "prefix"
    root.mkdir()
    prefix.mkdir()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "game_tag": "AZUPRO_JP",
                "version": "1.0.2",
                "base_url": "http://127.0.0.1:9",
                "files": [{"path": POOL, "size": 3, "crc64": f"{yostar.crc64(b'abc'):016x}"}],
            }
        ),
        encoding="utf-8",
    )
    ctx = make_context(
        tmp_path,
        AzurPromiliaBackend.kind,
        {"install_dir": str(root), "prefix": str(prefix), "manifest_file": str(manifest_path)},
    )
    with pytest.raises(BackendError, match="not in the game's file list: not/listed.r"):
        AzurPromiliaBackend(ctx).repair_files([POOL, "not/listed.r"])
    assert not (root / POOL).exists()
