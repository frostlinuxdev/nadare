# SPDX-License-Identifier: GPL-3.0-or-later
"""#1936: Endfield updates from the publisher's patch archive, with the full package behind it.

The archives here are built by the test: a WinZip AES-256 (AE-2) zip split in parts, holding a
``patch.json``, a ``delete_files.txt``, whole files and real ``HDIFFSF20`` diffs from
``tests/data/hdiffpatch``. ``aes256_7zip.zip`` was made by 7-Zip (``-tzip -mem=AES256``) so the
reader is also checked against a zip it did not write.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import struct
import zlib
from pathlib import Path

import pytest
from _backend_helpers import make_context
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from nadare.backends import direct_games
from nadare.core import directdl as dd
from nadare.core import endfieldpatch, hpatch
from nadare.core.events import Cancelled
from nadare.core.sources import endfield

FIX = Path(__file__).parent / "fixtures" / "endfield_1936"
HDIFF = Path(__file__).parent / "data" / "hdiffpatch"
PASSWORD = "fixture-password"
INFO_URL = "https://cdn.test/patches/1.6.4/v2/patch.json"


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # noqa: S324


def _hdiff_inputs() -> dict[str, bytes]:
    spec = importlib.util.spec_from_file_location("hpatch_inputs_1936", HDIFF / "inputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.inputs()


# ---- a WinZip AE-2 writer, block by block (the reader under test works in batches) -----------


def _ctr(key: bytes, data: bytes) -> bytes:
    encrypt = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    out = bytearray()
    for index in range(0, len(data), 16):
        counter = (index // 16 + 1).to_bytes(16, "little")
        stream = encrypt.update(counter)
        out += bytes(a ^ b for a, b in zip(data[index : index + 16], stream, strict=False))
    return bytes(out)


def _ae2_body(name: str, data: bytes, password: str, deflate: bool) -> tuple[bytes, int]:
    if deflate:
        packer = zlib.compressobj(9, zlib.DEFLATED, -15)
        payload = packer.compress(data) + packer.flush()
    else:
        payload = data
    salt = hashlib.sha256(name.encode()).digest()[:16]
    keys = hashlib.pbkdf2_hmac("sha1", password.encode(), salt, 1000, 66)
    cipher = _ctr(keys[:32], payload)
    mac = hmac.new(keys[32:64], cipher, hashlib.sha1).digest()[:10]
    return salt + keys[64:] + cipher + mac, (8 if deflate else 0)


def _aes_zip(entries: dict[str, bytes], password: str = PASSWORD) -> bytes:
    """A zip whose every entry is AES-256 encrypted, AE-2 (no CRC), as the publisher's is."""
    out = bytearray()
    central = bytearray()
    for name, data in entries.items():
        raw = name.encode()
        body, method = _ae2_body(name, data, password, deflate=len(data) > 64)
        extra = struct.pack("<HHH2sBH", 0x9901, 7, 2, b"AE", 3, method)
        offset = len(out)
        out += struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            51,
            1,
            99,
            0,
            0,
            0,
            len(body),
            len(data),
            len(raw),
            len(extra),
        )
        out += raw + extra + body
        central += struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            63,
            51,
            1,
            99,
            0,
            0,
            0,
            len(body),
            len(data),
            len(raw),
            len(extra),
            0,
            0,
            0,
            0,
            offset,
        )
        central += raw + extra
    start = len(out)
    out += central
    out += struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central), start, 0
    )
    return bytes(out)


def _split(blob: bytes, count: int) -> list[bytes]:
    size = -(-len(blob) // count)
    return [blob[i : i + size] for i in range(0, len(blob), size)]


# ---- the reader ------------------------------------------------------------------------------


def test_extract_does_not_follow_a_link_at_its_output(tmp_path):
    # A link planted at the patch's diff.tmp must not send the write outside the game (#2266).
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep")
    out = tmp_path / "diff.tmp"
    out.symlink_to(outside)
    with endfieldpatch.AesZip([FIX / "aes256_7zip.zip"], PASSWORD) as archive:
        with pytest.raises(OSError):
            archive.extract("tiny.bin", out)
    assert outside.read_bytes() == b"keep"


def test_extract_replaces_an_old_regular_output(tmp_path):
    out = tmp_path / "diff.tmp"
    out.write_bytes(b"old and longer than seven bytes")
    with endfieldpatch.AesZip([FIX / "aes256_7zip.zip"], PASSWORD) as archive:
        assert archive.extract("tiny.bin", out) == 7
    assert out.read_bytes() == bytes(range(7))


def test_a_7zip_made_aes256_zip_reads_back():
    with endfieldpatch.AesZip([FIX / "aes256_7zip.zip"], PASSWORD) as archive:
        assert archive.read("text.txt") == b"Endfield delta fixture. " * 40  # deflated inside
        assert archive.read("tiny.bin") == bytes(range(7))  # stored inside


def test_a_wrong_password_is_refused():
    with endfieldpatch.AesZip([FIX / "aes256_7zip.zip"], "not-it") as archive:
        with pytest.raises(endfieldpatch.AesZipError):
            archive.read("text.txt")


def test_a_zip_split_in_parts_reads_across_the_cuts(tmp_path):
    data = bytes(range(256)) * 40
    paths = []
    for index, part in enumerate(_split(_aes_zip({"a/b.bin": data, "c.txt": b"x"}), 3), 1):
        path = tmp_path / f"p.zip.{index:03}"
        path.write_bytes(part)
        paths.append(path)
    with endfieldpatch.AesZip(paths, PASSWORD) as archive:
        assert archive.read("a/b.bin") == data
        assert archive.read("c.txt") == b"x"
        out = tmp_path / "out.bin"
        assert archive.extract("a/b.bin", out) == len(data)
        assert out.read_bytes() == data


def test_a_changed_byte_fails_the_authentication(tmp_path):
    data = bytes(range(200))
    blob = bytearray(_aes_zip({"f.bin": data}))
    blob[60] ^= 1  # inside the encrypted data
    path = tmp_path / "p.zip"
    path.write_bytes(bytes(blob))
    with endfieldpatch.AesZip([path], PASSWORD) as archive:
        with pytest.raises(endfieldpatch.AesZipError):
            archive.read("f.bin")


# ---- the source ------------------------------------------------------------------------------


def _reply(**changes) -> bytes:
    data = json.loads((FIX / "get_latest_1.6.4.json").read_text())
    for key, value in changes.items():
        if key.startswith("patch_"):
            data["patch"][key[6:]] = value
        else:
            data[key] = value
    return json.dumps(data).encode()


def _fetching(*replies):
    seen: list[str] = []
    queue = list(replies)

    def fetch(url, headers=None):
        seen.append(url)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return fetch, seen


def test_an_installed_version_asks_for_its_patch():
    fetch, seen = _fetching(_reply())
    plan = endfield.resolve(fetch, installed_version="1.6.4")

    assert seen == [endfield.API + "&version=1.6.4"]
    info = plan.extra[endfieldpatch.EXTRA_KEY]
    assert isinstance(info, endfieldpatch.PatchInfo)
    assert (info.from_version, info.to_version) == ("1.6.4", "1.7.2")
    assert len(info.parts) == 7
    assert info.package_size == 7302612332
    assert info.total_size == 15725500749
    assert sum(part.size for part in info.parts) == info.package_size
    assert info.info.url.endswith("/1.6.4/v2/patch.json")
    assert info.info.md5 == "910ee4225493d3dced566ad9a028fd1d"
    assert info.password == PASSWORD
    # The size before the click is the patch's, not the whole package's (#1966).
    assert dd.FULL_UPDATE_KEY not in plan.extra
    # The full package is still the plan the sync runs after the patch.
    assert plan.archives and len(plan.archives[0].parts) == 2


def test_the_password_never_shows_in_a_repr():
    fetch, _ = _fetching(_reply())
    plan = endfield.resolve(fetch, installed_version="1.6.4")
    assert PASSWORD not in repr(plan)
    assert PASSWORD not in repr(plan.extra[endfieldpatch.EXTRA_KEY])
    assert PASSWORD not in str(plan.extra[endfieldpatch.EXTRA_KEY])


def test_no_installed_version_asks_as_before():
    fetch, seen = _fetching(_reply())
    plan = endfield.resolve(fetch)
    assert seen == [endfield.API]
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True
    assert endfieldpatch.EXTRA_KEY not in plan.extra


def test_no_patch_object_keeps_the_full_download_and_says_why():
    fetch, _ = _fetching(_reply(patch=None, request_version="1.6.2"))
    plan = endfield.resolve(fetch, installed_version="1.6.2")
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True
    assert endfieldpatch.EXTRA_KEY not in plan.extra
    assert "no patch from 1.6.2" in plan.extra[endfieldpatch.NO_PATCH_KEY]


def test_a_reply_for_another_version_is_not_used_as_a_patch():
    fetch, _ = _fetching(_reply())  # request_version 1.6.4
    plan = endfield.resolve(fetch, installed_version="1.5.3")
    assert endfieldpatch.EXTRA_KEY not in plan.extra
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True


@pytest.mark.parametrize(
    "change",
    [
        {"patch_cd_key": ""},
        {"patch_v2_patch_info_url": "http://cdn.test/patch.json"},
        {"patch_v2_patch_info_md5": None},
        {"patch_patches": []},
        {"patch_total_size": "lots"},
        {"patch_patches": [{"url": "https://x/p.zip.001", "md5": "", "package_size": "1"}]},
    ],
)
def test_an_incomplete_patch_object_keeps_the_full_download(change):
    fetch, _ = _fetching(_reply(**change))
    plan = endfield.resolve(fetch, installed_version="1.6.4")
    assert endfieldpatch.EXTRA_KEY not in plan.extra
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True
    assert plan.extra[endfieldpatch.NO_PATCH_KEY]


def test_a_failed_versioned_ask_falls_back_to_the_plain_one():
    fetch, seen = _fetching(dd.DirectError("boom"), _reply(patch=None))
    plan = endfield.resolve(fetch, installed_version="1.6.4")
    assert seen == [endfield.API + "&version=1.6.4", endfield.API]
    assert plan.extra.get(dd.FULL_UPDATE_KEY) is True


@pytest.mark.parametrize("version", ["1.6.4&channel=1", "../1", "", " 1.6.4", "x" * 40])
def test_an_odd_installed_version_is_not_sent(version):
    fetch, seen = _fetching(_reply())
    plan = endfield.resolve(fetch, installed_version=version)
    assert seen == [endfield.API]
    assert endfieldpatch.EXTRA_KEY not in plan.extra


# ---- applying --------------------------------------------------------------------------------

DIFF = "Endfield_Data/StreamingAssets/VFS/AA/NEW1.chk"
DIFF2 = "Endfield_Data/StreamingAssets/VFS/AA/NEW2.chk"
BASE = "Endfield_Data/StreamingAssets/VFS/AA/OLD1.chk"
BASE2 = "Endfield_Data/StreamingAssets/VFS/AA/OLD2.chk"
WHOLE = "Endfield_Data/StreamingAssets/VFS/BB/WHOLE.chk"
TYPE2 = "Endfield_Data/StreamingAssets/VFS/BB/TYPE2.blc"
ODD = "Endfield_Data/StreamingAssets/VFS/BB/ODD.chk"
SAME = "Endfield_Data/StreamingAssets/VFS/CC/SAME.chk"


class Setup:
    def __init__(self, tmp_path: Path, *, files=None, deletes="", password=PASSWORD, parts=3):
        data = _hdiff_inputs()
        self.old, self.new = data["old.bin"], data["new.bin"]
        self.whole = b"whole file " * 200
        self.root = tmp_path / "game"
        self.root.mkdir(parents=True)
        for rel, content in ((BASE, self.old), (BASE2, self.old), (SAME, b"same")):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes(content)
        patch = (HDIFF / "p-sf-none.hdiff").read_bytes()
        self.files = files if files is not None else self.default_files(len(patch))
        self.patch_json = json.dumps(
            {"version": "1.7.2", "vfs_base_path": "", "files": self.files, "schema_version": 1}
        ).encode()
        blob = _aes_zip(
            {
                "patch.json": self.patch_json,
                "delete_files.txt": deletes.encode(),
                "vfs_files/vfs_patch/diff_1.7.2_1.6.4/AA_NEW1.chk_patch": patch,
                "vfs_files/vfs_patch/diff_1.7.2_1.6.4/AA_NEW2.chk_patch": patch,
                "vfs_files/files/" + WHOLE: self.whole,
                "vfs_files/files/" + TYPE2: b"type two",
            },
            password,
        )
        self.blobs = _split(blob, parts)
        self.part_files = tuple(
            dd.RemoteFile(
                path=f"x_1_7_2_1_6_4.zip.{index:03}",
                url=f"https://cdn.test/v2/x_1_7_2_1_6_4.zip.{index:03}",
                size=len(part),
                md5=_md5(part),
            )
            for index, part in enumerate(self.blobs, 1)
        )
        self.info = endfieldpatch.PatchInfo(
            from_version="1.6.4",
            to_version="1.7.2",
            parts=self.part_files,
            package_size=len(blob),
            total_size=len(blob) * 3,
            info=dd.RemoteFile(
                path="patch.json",
                url=INFO_URL,
                size=len(self.patch_json),
                md5=_md5(self.patch_json),
            ),
            password=PASSWORD,
        )
        self.downloads: list[str] = []
        self.free = 1 << 40

    def default_files(self, patch_size: int) -> list[dict]:
        new_md5 = _md5(self.new)

        def diff(name, base, patch):
            return {
                "name": name,
                "name_path": "",
                "md5": new_md5,
                "size": len(self.new),
                "diffType": 1,
                "patch": [
                    {
                        "base_file": base,
                        "base_file_path": "",
                        "base_md5": _md5(self.old),
                        "base_size": len(self.old),
                        "patch": patch,
                        "patch_path": "",
                        "patch_size": patch_size,
                    }
                ],
            }

        return [
            diff(DIFF, BASE, "diff_1.7.2_1.6.4/AA_NEW1.chk_patch"),
            diff(DIFF2, BASE2, "diff_1.7.2_1.6.4/AA_NEW2.chk_patch"),
            {
                "name": WHOLE,
                "name_path": "",
                "md5": _md5(self.whole),
                "size": len(self.whole),
                "diffType": 1,
                "local_path": "vfs_files/files/" + WHOLE,
            },
            {
                "name": TYPE2,
                "name_path": "",
                "md5": _md5(b"type two"),
                "size": 8,
                "diffType": 2,
                "local_path": "vfs_files/files/" + TYPE2,
            },
            {
                "name": ODD,
                "name_path": "",
                "md5": _md5(b"odd"),
                "size": 3,
                "diffType": 7,
                "local_path": "vfs_files/files/" + ODD,
            },
            {"name": SAME, "name_path": "", "md5": _md5(b"same"), "size": 4, "diffType": 1},
        ]

    def fetch(self, url, headers=None):
        assert url == INFO_URL
        return self.patch_json

    def download(self, rf, path, *, emit=None, cancel=None):
        # As directdl's downloader: a part already here with its md5 is not fetched again.
        if path.is_file() and _md5(path.read_bytes()) == rf.md5:
            return
        self.downloads.append(rf.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.blobs[self.part_files.index(rf)])

    def apply(self, **kwargs):
        return endfieldpatch.apply(
            self.info,
            self.root,
            fetch=self.fetch,
            download=self.download,
            free_bytes=lambda path: self.free,
            **kwargs,
        )

    def work(self) -> Path:
        return self.root / dd.STATE_DIR / endfieldpatch.WORK_DIR


def test_a_patch_rebuilds_diffed_and_whole_files_and_checks_each(tmp_path):
    s = Setup(tmp_path)
    outcome = s.apply()

    assert (s.root / DIFF).read_bytes() == s.new
    assert (s.root / DIFF2).read_bytes() == s.new
    assert (s.root / WHOLE).read_bytes() == s.whole
    assert outcome.patched == 2
    assert outcome.whole == 1
    # A diffType it does not know, and the one it does not apply, go to the full download.
    assert not (s.root / ODD).exists()
    assert not (s.root / TYPE2).exists()
    assert len(outcome.left) == 2
    # Bases stay: the delete list goes after the full package's check, not here.
    assert (s.root / BASE).read_bytes() == s.old
    assert (s.root / SAME).read_bytes() == b"same"
    assert sorted(s.downloads) == sorted(p.path for p in s.part_files)
    assert outcome.downloaded_bytes == s.info.package_size
    assert not s.work().exists()  # the archive goes once it was used


def test_a_result_with_the_wrong_md5_never_replaces_anything(tmp_path):
    s = Setup(tmp_path)
    s.files[0]["md5"] = "0" * 32
    s.__init__(tmp_path / "again", files=s.files)  # rebuild with the changed list
    outcome = s.apply()

    assert not (s.root / DIFF).exists()
    assert (s.root / DIFF2).read_bytes() == s.new  # one bad file does not stop the others
    assert any(DIFF in note for note in outcome.left)
    assert not [p for p in s.root.rglob("*") if p.name.endswith(".part")]


def test_a_base_that_is_not_the_one_the_patch_wants_is_left_alone(tmp_path):
    s = Setup(tmp_path)
    (s.root / BASE).write_bytes(s.old[:-1])  # another size
    outcome = s.apply()
    assert not (s.root / DIFF).exists()
    assert (s.root / BASE).read_bytes() == s.old[:-1]
    assert outcome.patched == 1


def test_a_symlinked_base_or_target_is_not_followed(tmp_path):
    s = Setup(tmp_path)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(s.old)
    (s.root / BASE).unlink()
    (s.root / BASE).symlink_to(outside)
    elsewhere = tmp_path / "elsewhere.chk"
    elsewhere.write_bytes(b"keep")
    (s.root / DIFF2).symlink_to(elsewhere)
    outcome = s.apply()
    assert not (s.root / DIFF).exists()
    assert (s.root / DIFF2).is_symlink()
    assert elsewhere.read_bytes() == b"keep"
    assert outcome.patched == 0


def test_an_unsafe_name_in_the_list_writes_nothing_outside(tmp_path):
    s = Setup(tmp_path)
    files = s.files
    files[2]["name"] = "../escaped.chk"
    files[0]["patch"][0]["base_file"] = "/etc/hostname"
    s.__init__(tmp_path / "again", files=files)
    outcome = s.apply()
    assert not (tmp_path / "again" / "escaped.chk").exists()
    assert not (s.root / DIFF).exists()
    assert outcome.whole == 0
    assert (s.root / DIFF2).read_bytes() == s.new


def test_a_wrong_password_takes_the_whole_update_to_the_full_download(tmp_path):
    s = Setup(tmp_path, password="another")
    with pytest.raises(endfieldpatch.PatchUnavailable):
        s.apply()
    assert not (s.root / DIFF).exists()
    assert not (s.root / WHOLE).exists()
    assert not s.work().exists()  # nothing left to resume: the space is the full download's


def test_not_enough_free_space_takes_the_full_download_before_any_byte(tmp_path):
    s = Setup(tmp_path)
    s.free = s.info.total_size - 1
    with pytest.raises(endfieldpatch.PatchUnavailable, match="free space"):
        s.apply()
    assert s.downloads == []


def test_a_patch_list_that_does_not_match_its_md5_is_not_used(tmp_path):
    s = Setup(tmp_path)
    s.patch_json = s.patch_json + b" "
    with pytest.raises(endfieldpatch.PatchUnavailable):
        s.apply()
    assert s.downloads == []


def test_a_stop_keeps_the_download_and_a_second_run_finishes(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    real = hpatch.apply
    calls = []

    def stop_after_one(*args, **kwargs):
        calls.append(args)
        real(*args, **kwargs)
        raise Cancelled()

    monkeypatch.setattr(hpatch, "apply", stop_after_one)
    with pytest.raises(Cancelled):
        s.apply()
    assert (s.root / DIFF).read_bytes() == s.new  # replaced, checked, before the stop
    assert s.work().exists()  # the parts stay for the next run
    monkeypatch.setattr(hpatch, "apply", real)

    fetched = list(s.downloads)
    outcome = s.apply()
    assert s.downloads == fetched  # resumed, nothing fetched again
    assert outcome.already == 1
    assert outcome.patched == 1
    assert (s.root / DIFF2).read_bytes() == s.new
    assert len(calls) == 1


def test_the_delete_list_keeps_only_safe_names_that_are_not_targets(tmp_path):
    deletes = "\n".join(
        [
            "Endfield_Data\\StreamingAssets\\VFS\\AA\\OLD1.chk",
            "../outside.bin",
            "/etc/passwd",
            "",
            "  " + WHOLE + "  ",
            ".nadare/install.json",
            "Endfield_Data/StreamingAssets/VFS/AA/OLD2.chk\r",
        ]
    )
    s = Setup(tmp_path, deletes=deletes)
    outcome = s.apply()
    assert outcome.deletes == (BASE, BASE2)


def test_the_outcome_line_says_what_ran():
    outcome = endfieldpatch.Outcome(patched=2, whole=1, already=1, left=["x: y"])
    line = endfieldpatch.describe(outcome)
    assert "2 patched" in line and "1 whole" in line and "1 left to the full download" in line


# ---- the backend -----------------------------------------------------------------------------


def _backend(tmp_path, installed="1.6.4"):
    ctx = make_context(tmp_path, "direct-endfield", {"prefix": str(tmp_path / "pfx")})
    backend = direct_games.EndfieldBackend(ctx)
    root = backend.install_dir()
    root.mkdir(parents=True)
    (root / "Endfield.exe").write_bytes(b"MZ")
    (root / "old.chk").write_bytes(b"retired")
    if installed:
        backend._write_version_file(installed, "endfield")
    lines: list[str] = []
    backend.info = lines.append
    return backend, lines


def _patch_plan(reply: bytes | None = None, installed="1.6.4") -> dd.Plan:
    fetch, _ = _fetching(reply or _reply())
    return endfield.resolve(fetch, installed_version=installed)


def test_the_backend_asks_with_the_installed_version(tmp_path):
    backend, _ = _backend(tmp_path)
    assert backend.plan_kwargs() == {"installed_version": "1.6.4"}
    fresh, _ = _backend(tmp_path / "fresh", installed="")
    assert fresh.plan_kwargs() == {}


def test_an_update_patches_then_syncs_then_removes_the_delete_list(tmp_path, monkeypatch):
    backend, lines = _backend(tmp_path)
    plan = _patch_plan()
    backend._load_manifest = lambda: plan
    seen = []

    def apply(info, root, **kwargs):
        seen.append(("patch", info.from_version))
        return endfieldpatch.Outcome(patched=3, downloaded_bytes=10, deletes=("old.chk",))

    def sync(plan, dest, **kwargs):
        seen.append(("sync", (dest / "old.chk").exists()))
        return {"downloaded": 0, "skipped": 1}

    monkeypatch.setattr(endfieldpatch, "apply", apply)
    monkeypatch.setattr(dd, "sync", sync)
    backend._sync_direct()

    assert seen == [("patch", "1.6.4"), ("sync", True)]
    assert not (backend.install_dir() / "old.chk").exists()
    said = [line for line in lines if "1.6.4 -> 1.7.2 by " in line]
    assert len(said) == 1 and "by patch" in said[0], lines


def test_a_failed_patch_falls_back_to_the_full_download(tmp_path, monkeypatch):
    backend, lines = _backend(tmp_path)
    plan = _patch_plan()
    backend._load_manifest = lambda: plan
    synced = []

    def apply(info, root, **kwargs):
        raise endfieldpatch.PatchUnavailable("the archive could not be opened")

    monkeypatch.setattr(endfieldpatch, "apply", apply)
    monkeypatch.setattr(dd, "sync", lambda *a, **k: synced.append(1) or {"downloaded": 1})
    backend._sync_direct()

    assert synced == [1]
    assert (backend.install_dir() / "old.chk").exists()
    said = [line for line in lines if "1.6.4 -> 1.7.2 by " in line]
    assert len(said) == 1, lines
    assert "full download" in said[0] and "could not be opened" in said[0]
    assert PASSWORD not in "\n".join(lines)


def test_a_cancel_during_the_patch_stops_the_update(tmp_path, monkeypatch):
    backend, _ = _backend(tmp_path)
    plan = _patch_plan()
    backend._load_manifest = lambda: plan

    def apply(info, root, **kwargs):
        raise Cancelled()

    monkeypatch.setattr(endfieldpatch, "apply", apply)
    monkeypatch.setattr(dd, "sync", lambda *a, **k: pytest.fail("no sync after a stop"))
    with pytest.raises(Cancelled):
        backend._sync_direct()


def test_no_patch_says_why_the_full_download_runs(tmp_path, monkeypatch):
    backend, lines = _backend(tmp_path, installed="1.6.2")
    plan = _patch_plan(_reply(patch=None, request_version="1.6.2"), installed="1.6.2")
    backend._load_manifest = lambda: plan
    monkeypatch.setattr(endfieldpatch, "apply", lambda *a, **k: pytest.fail("no patch to apply"))
    monkeypatch.setattr(dd, "sync", lambda *a, **k: {"downloaded": 1})
    backend._sync_direct()
    said = [line for line in lines if "1.6.2 -> 1.7.2 by " in line]
    assert len(said) == 1 and "full download" in said[0] and "no patch" in said[0], lines


def test_the_update_size_is_the_patch_and_never_refuses_the_full_path(tmp_path, monkeypatch):
    backend, _ = _backend(tmp_path)
    plan = _patch_plan()
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()

    sizes = backend.published_update_sizes()
    assert sizes == {"update_download_bytes": 7302612332, "update_disk_bytes": 15725500749}
    # A disk too small for the patch takes the full download; it does not refuse the update.
    assert backend.update_space_needed() == 0


def test_a_patch_for_another_installed_version_is_not_the_update_size(tmp_path):
    backend, _ = _backend(tmp_path, installed="1.5.3")
    plan = _patch_plan()  # a patch from 1.6.4
    backend._load_manifest = lambda: plan
    backend.refresh_published_version()
    assert backend.published_update_sizes().get("update_download_bytes") != 7302612332


# ---- versions from the reply never leave the patch's work folder ---------------------------

ESCAPES = ["1.7.2/../../../../escape", "../escape", "1.7.2/x", "/abs", "..", "1.7.2\x00x"]


@pytest.mark.parametrize("version", ESCAPES)
def test_a_target_version_that_is_not_a_plain_name_gets_no_patch(version):
    fetch, _ = _fetching(_reply(version=version))
    try:
        plan = endfield.resolve(fetch, installed_version="1.6.4")
    except dd.DirectError:
        return  # refusing the whole reply is fine too
    assert endfieldpatch.EXTRA_KEY not in plan.extra
    assert endfieldpatch.NO_PATCH_KEY in plan.extra


@pytest.mark.parametrize("field", ["from_version", "to_version"])
@pytest.mark.parametrize("version", ["../../../escape", "1.7.2/../../../../escape", "/abs"])
def test_apply_refuses_a_version_that_would_leave_the_work_folder(tmp_path, field, version):
    import dataclasses

    s = Setup(tmp_path)
    s.info = dataclasses.replace(s.info, **{field: version})
    before = set(tmp_path.rglob("*"))
    with pytest.raises(endfieldpatch.PatchUnavailable):
        s.apply()
    assert s.downloads == []
    created = sorted(set(tmp_path.rglob("*")) - before)
    assert all(p.is_relative_to(s.root / dd.STATE_DIR) for p in created), created
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("where", ["state", "work_dir", "version_dir"])
def test_apply_refuses_a_symlink_on_the_patch_work_path(tmp_path, where):
    """#2266: a symlink anywhere on .nadare/endfield-patch/<from>-<to> is refused."""
    s = Setup(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    state = s.root / dd.STATE_DIR
    work_dir = state / endfieldpatch.WORK_DIR
    version_dir = work_dir / f"{s.info.from_version}-{s.info.to_version}"
    if where == "state":
        state.symlink_to(outside)
    elif where == "work_dir":
        state.mkdir(parents=True, exist_ok=True)
        work_dir.symlink_to(outside)
    else:
        work_dir.mkdir(parents=True, exist_ok=True)
        version_dir.symlink_to(outside)

    with pytest.raises(endfieldpatch.PatchUnavailable, match="symlink"):
        s.apply()
    assert s.downloads == []
    assert list(outside.iterdir()) == []


def test_apply_resumes_a_real_work_folder_and_clears_stale_siblings(tmp_path):
    """#2266 neighbour: a real <from>-<to> folder still resumes while stale siblings are cleared."""
    s = Setup(tmp_path)
    work_dir = s.root / dd.STATE_DIR / endfieldpatch.WORK_DIR
    version_dir = work_dir / f"{s.info.from_version}-{s.info.to_version}"
    version_dir.mkdir(parents=True)
    first_part = s.part_files[0]
    (version_dir / first_part.path).write_bytes(s.blobs[0])
    stale = work_dir / "1.0.0-1.1.0"
    stale.mkdir()
    (stale / "old.part").write_bytes(b"stale")

    outcome = s.apply()
    assert outcome.patched == 2
    assert first_part.path not in s.downloads
    assert not stale.exists()
    assert not work_dir.exists()


def test_every_patched_file_is_on_disk_before_it_replaces_the_live_one(tmp_path, monkeypatch):
    # #2322: a power cut during an update must not leave live game files empty.
    import os

    from nadare.core import hpatch

    s = Setup(tmp_path)
    synced: set[str] = set()
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        synced.add(os.readlink(f"/proc/self/fd/{fd}"))
        return real_fsync(fd)

    replaced: list[str] = []
    unsynced: list[str] = []

    def replace(src, dst, **kw):
        if s.root in Path(dst).parents and dd.STATE_DIR not in Path(dst).parts:
            replaced.append(Path(dst).relative_to(s.root).as_posix())
            if str(src) not in synced:  # collected: the patcher would catch an exception
                unsynced.append(str(dst))
        return real_replace(src, dst, **kw)

    for module in (endfieldpatch, hpatch):
        monkeypatch.setattr(module.os, "fsync", fsync)
        monkeypatch.setattr(module.os, "replace", replace)
    s.apply()
    assert {DIFF, DIFF2, WHOLE} <= set(replaced)
    assert unsynced == []
