# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Direct-download source for Neverness to Everness (global).

Perfect World's patcher publishes a ``ResList.bin`` per version: an XML file list in a
small container (see :func:`decode_container`). Everything needed to read it
comes from the public entry config; nothing in it is a secret.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Collection
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import directdl, lastdiff
from . import Fetch, NoAnswer, _aes, default_fetch, host_fetch

ENTRY_CONFIG_URL = (
    "https://ntecdn1.perfectworld.com/clientRes/publish_PC/Version/Windows/config.xml"
)
MAGIC = b"PatcherXML0\x00"
EXE = "Client/WindowsNoEditor/HT/Binaries/Win64/HTGame.exe"

#: The voice packs, one optional tag each up to 1.5 (#2373). Every other optional tag is part
#: of the game: 1.6 ships more paks, the voices and the story movies as ``ManageResTag`` and
#: ``MoviesTag``, and a plan without them would remove what the install had (#2580).
VOICE_TAGS = frozenset({"pakchunk101", "pakchunk102", "pakchunk103", "pakchunk104"})

#: The editions Perfect World publishes (#2829): the folder below the game folder, what the
#: branch name ends in, and the tag of Nadare's records. UHD stays where Nadare always put it;
#: HD goes where the publisher's launcher keeps it. Separate records mean a sync of one edition
#: never prunes the other's files.
UHD, HD = "uhd", "hd"
EDITIONS = {UHD: ("", "", "nte"), HD: ("hd/", "_SD", "nte-hd")}

#: The entry config names the hosts that serve the same tree; a few is all a real one has.
MAX_HOSTS = 4

_MAX_XML = 64 * 1024 * 1024
_MAX_MANIFEST = 16 * 1024 * 1024
_MD5 = re.compile(r"[0-9a-fA-F]{32}")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")
_BRANCH = re.compile(r"[A-Za-z0-9_]+")


def _int(value: Any, what: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise directdl.DirectError(f"invalid {what}: {value!r}") from exc
    if number < 0:
        raise directdl.DirectError(f"negative {what}: {value!r}")
    return number


def _md5(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _MD5.fullmatch(value):
        raise directdl.DirectError(f"invalid md5 for {what}: {value!r}")
    return value.lower()


def decode_container(data: bytes, app_id: str) -> str:
    """Decrypt and inflate a ``PatcherXML0`` container to its XML text.

    Raises :class:`directdl.DirectError` for a wrong magic, bad padding, a failed
    inflate, or an inflated length that differs from the stored one.
    """
    if not isinstance(data, bytes) or len(data) < 32 or data[:12] != MAGIC:
        raise directdl.DirectError("not a PatcherXML0 container")
    (stored,) = struct.unpack("<I", data[12:16])
    if stored > _MAX_XML:
        raise directdl.DirectError("PatcherXML0 manifests XML is too large")
    if stored <= 0:
        # zlib reads max_length=0 as "no limit", so an empty declared size must not get that far
        raise directdl.DirectError("PatcherXML0 declares no XML")
    body = data[16:]
    if not body or len(body) % 16:
        raise directdl.DirectError("PatcherXML0 ciphertext has an invalid length")

    key = (str(app_id) + "@Patcher").ljust(16, "0")[:16].encode("ascii", "strict")
    iv = b"PatcherSDK".ljust(16, b"0")
    try:
        plain = _aes.pkcs7_unpad(_aes.aes128_cbc_decrypt(key, iv, body))
        stream = zlib.decompressobj()
        inflated = stream.decompress(plain, stored)
        if stream.unconsumed_tail or not stream.eof or stream.unused_data:
            raise directdl.DirectError("PatcherXML0 payload is larger than declared")
        if len(inflated) != stored:
            raise directdl.DirectError("PatcherXML0 length does not match its header")
        return inflated.decode("utf-8")
    except directdl.DirectError:
        raise
    except (ValueError, TypeError, zlib.error, UnicodeError) as exc:
        raise directdl.DirectError(f"cannot decode PatcherXML0 container: {exc}") from exc


def _xml(data: bytes, what: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError, TypeError) as exc:
        raise directdl.DirectError(f"{what} is not valid XML") from exc


#: A file of a voice pack: ``pakchunk103-Windows.pak``, ``pakchunk103140-Windows_0_P.sig``. From
#: 1.6 on no tag names the languages, only these file names do (#2857).
_VOICE_FILE = re.compile(r"/TagPatchPaks/(pakchunk10[1-4])(?:\d{3})?-[^/]*$")
_VOICE_FOLDER = "Client/WindowsNoEditor/HT/Content/TagPatchPaks"


def voice_tags_in(root: Path) -> frozenset[str]:
    """The voice packs with a game file below ``root``, an edition's folder."""
    try:
        names = [p.name for p in (root / _VOICE_FOLDER).iterdir() if p.suffix == ".pak"]
    except OSError:
        return frozenset()
    found = (_VOICE_FILE.search(f"/TagPatchPaks/{name}") for name in names)
    return frozenset(match.group(1) for match in found if match)


def plan_from_xml(
    xml: str,
    res_url: str,
    version: str,
    *,
    patches: str | None = None,
    tags: str | Collection[str] = "none",
    edition: str = UHD,
) -> directdl.Plan:
    """Build the plan for the selected tags from a decoded ResList.

    ``edition`` (:data:`EDITIONS`) puts the listed paths in that edition's folder (#2829).

    ``res_url`` is the CDN root of the branch (``.../clientRes/PC_140``). Top-level
    ``<Res>`` elements become whole files at ``Res/<md5[0]>/<md5>.<size>``; each
    ``<Package><Pak>`` becomes a ``("slices",)`` archive whose ``<Entry>`` records
    are the members (``offset``/``size``/``md5``). ``<BaseVersion>`` (optional tags): a
    voice tag (:data:`VOICE_TAGS`) is included for ``tags="all"`` or when its name is in a
    collection of names (#2373), and left out for ``"none"``; every other tag is always
    included (#2580), without the files of a voice pack that was not chosen (#2857).
    Always skip paths listed in ``<Ignored>``. Raises :class:`directdl.DirectError` on malformed
    or hostile input.

    ``patches`` is the decoded ``lastdiff.bin`` that came in the same zip: its rows let an
    update patch the objects already installed instead of downloading them whole (#1961).
    A list Nadare cannot use only means no patches, never a failed plan.
    """
    if urlparse(res_url).scheme != "https":
        raise directdl.DirectError(f"refusing a non-https URL: {res_url!r}")
    if not isinstance(xml, str) or len(xml) > _MAX_MANIFEST:
        raise directdl.DirectError("ResList is too large or not text")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise directdl.DirectError("refusing a ResList with entity declarations")
    root = _xml(xml.encode("utf-8"), "ResList")
    root_url = res_url.rstrip("/")
    folder, _suffix, game_tag = _edition(edition)

    elements = list(root)
    wanted = None if tags == "all" else frozenset(() if tags == "none" else tags)
    for base in root.findall("BaseVersion"):
        name = base.get("tag")
        if wanted is None or name in wanted or name not in VOICE_TAGS:
            for tag in base.findall("ResList"):
                elements.extend(tag)

    # Files the client writes itself (server lists, launcher config): the patcher
    # lists them in the manifest but never installs or checks them.
    ignored = {
        item.get("name")
        for element in elements
        if element.tag == "Ignored"
        for item in element.findall("Item")
    }

    def left_out(name: str | None) -> bool:
        voice = _VOICE_FILE.search(name or "") if wanted is not None else None
        return name in ignored or (voice is not None and voice[1] not in wanted)  # type: ignore[operator]

    files: list[directdl.RemoteFile] = []
    archives: list[directdl.Archive] = []
    for element in elements:
        if element.tag == "Res":
            filename = element.get("filename")
            if left_out(filename):
                continue
            md5 = _md5(element.get("md5"), "Res")
            size = _int(element.get("filesize"), "filesize")
            path = folder + directdl.safe_relative_path(filename)  # type: ignore[arg-type]
            files.append(
                directdl.RemoteFile(
                    path=path,
                    url=f"{root_url}/Res/{md5[0]}/{md5}.{size}",
                    size=size,
                    md5=md5,
                )
            )
        elif element.tag == "Package":
            for pak in element.findall("Pak"):
                md5 = _md5(pak.get("md5"), "Pak")
                size = _int(pak.get("filesize"), "filesize")
                name = f"{folder.replace('/', '-')}pak-{md5}"
                members: list[directdl.Member] = []
                for entry in pak.findall("Entry"):
                    entry_name = entry.get("name")
                    if left_out(entry_name):
                        continue
                    members.append(
                        directdl.Member(
                            path=folder + directdl.safe_relative_path(entry_name),  # type: ignore[arg-type]
                            offset=_int(entry.get("offset"), "offset"),
                            size=_int(entry.get("size"), "size"),
                            md5=_md5(entry.get("md5"), "Entry"),
                        )
                    )
                if not members:
                    continue
                archives.append(
                    directdl.Archive(
                        name=name,
                        source=directdl.RemoteFile(
                            path=name,
                            url=f"{root_url}/Res/{md5[0]}/{md5}.{size}",
                            size=size,
                            md5=md5,
                        ),
                        unwrap=("slices",),
                        members=tuple(members),
                        stream=True,  # Range-fetch only needed <Entry> slices (#2120)
                        # A changed Pak is a new object (pak-<md5>): the slot lets the next
                        # version find this one's record and remove what it dropped (#1824).
                        slot="client",
                    )
                )

    extra: dict[str, Any] = {}
    if patches:
        try:
            rows = lastdiff.parse(patches, root_url, files)
        except directdl.DirectError:
            rows = ()  # a damaged patch list only means whole objects
        if rows:
            extra[lastdiff.EXTRA_KEY] = rows
    return directdl.Plan(
        game_tag=game_tag,
        version=version,
        files=tuple(files),
        archives=tuple(archives),
        exe=folder + EXE,
        extra=extra,
        prune_files=True,  # #1825: the list is the whole install
    )


def _edition(edition: str) -> tuple[str, str, str]:
    try:
        return EDITIONS[edition]
    except KeyError:
        raise directdl.DirectError(f"unknown NTE edition: {edition!r}") from None


def require_game(plan: directdl.Plan) -> directdl.Plan:
    """``plan`` when it installs the game's program, loose or in a Pak; else refuse it.

    The list is the whole install: an empty one, or one whose entries moved to an element this
    reader does not know, would remove every file and still count as an update.
    """
    exe = (plan.exe or EXE).casefold()
    members = (m for archive in plan.archives for m in archive.members)
    if not any(item.path.casefold() == exe for item in (*plan.files, *members)):
        raise directdl.DirectError(f"the manifest does not install {plan.exe or EXE}")
    return plan


def _entry_config(data: bytes) -> tuple[tuple[str, ...], str, str]:
    root = _xml(data, "entry config")
    node = root.find("ResConfig")
    text = (node.text or "").strip() if node is not None else ""
    if not text:
        raise directdl.DirectError("entry config is missing ResConfig")
    try:
        decoded = base64.b64decode(text, validate=True)
        value = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError) as exc:
        raise directdl.DirectError("ResConfig is not valid base64 JSON") from exc
    if not isinstance(value, dict):
        raise directdl.DirectError("ResConfig is not a JSON object")

    cdns = value.get("gameResUrl")
    if (
        not isinstance(cdns, list)
        or not cdns
        or not all(isinstance(url, str) and urlparse(url).scheme == "https" for url in cdns)
    ):
        raise directdl.DirectError("ResConfig is missing an https gameResUrl")
    if len(cdns) > MAX_HOSTS:
        raise directdl.DirectError(f"ResConfig names too many hosts (over {MAX_HOSTS})")
    branch = value.get("branchName")
    if not isinstance(branch, str) or not _BRANCH.fullmatch(branch):
        raise directdl.DirectError("ResConfig has an invalid branchName")
    app_id = value.get("appId")
    if isinstance(app_id, bool) or not isinstance(app_id, (str, int)):
        raise directdl.DirectError("ResConfig has an invalid appId")
    app_id = str(app_id)
    if not app_id.isdigit():
        raise directdl.DirectError("ResConfig has a non-numeric appId")
    roots = tuple(f"{url.rstrip('/')}/{branch}" for url in cdns)
    return roots, app_id, branch


def _manifest_zip(data: bytes, what: str) -> tuple[bytes, bytes | None]:
    """``ResList.bin`` and, when the zip has it, ``lastdiff.bin`` from the same container."""
    limit = 16 * 1024 * 1024

    def member(name: str) -> bytes | None:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                info = zf.getinfo(name)
                if info.file_size > limit:
                    raise directdl.DirectError(f"{what} member is too large")
                with zf.open(info) as opened:
                    body = opened.read(limit + 1)
        except directdl.DirectError:
            raise
        except KeyError:
            return None
        except (OSError, EOFError, ValueError, zipfile.BadZipFile) as exc:
            raise directdl.DirectError(f"{what} is not a valid zip with {name}") from exc
        if len(body) > limit:
            raise directdl.DirectError(f"{what} member is too large")
        return body

    body = member("ResList.bin")
    if body is None:
        raise directdl.DirectError(f"{what} is not a valid zip with ResList.bin")
    try:
        patches = member("lastdiff.bin")
    except directdl.DirectError:
        patches = None  # a damaged patch list only means whole objects (#1961)
    return body, patches


MAX_BRANCH_HOPS = 4


def _text(root: ET.Element, tag: str) -> str:
    node = root.find(tag)
    return (node.text or "").strip() if node is not None else ""


def _next_branch(branch_xml: ET.Element, branch: str) -> tuple[tuple[str, ...], str, str] | None:
    """The branch this branch config hands the client on to, if any.

    A live branch's own ResConfig names the branch that replaced it (PC_140 -> PC_150
    once 1.5 went live). While that branch is still a running pre-release
    (``PreReleaseStatus`` other than ``end``) the current branch stays the live one.
    """
    if branch_xml.find("ResConfig") is None:
        return None
    nxt = _entry_config(ET.tostring(branch_xml))
    if nxt[2] == branch:
        return None
    if (
        _text(branch_xml, "PreReleaseBranch") == nxt[2]
        and _text(branch_xml, "PreReleaseStatus") != "end"
    ):
        return None
    return nxt


def _pre_release(branch_xml: ET.Element, branch: str) -> tuple[str, str] | None:
    """``(branch, version)`` of the next version while its predownload is open (#2856)."""
    if _text(branch_xml, "PreReleaseStatus") != "start":
        return None
    ahead, version = _text(branch_xml, "PreReleaseBranch"), _text(branch_xml, "PreReleaseVersion")
    if not ahead or not version or ahead == branch:
        return None
    if not _BRANCH.fullmatch(ahead) or not _VERSION.fullmatch(version):
        raise directdl.DirectError("branch config names an invalid pre-release")
    return ahead, version


def resolve(
    fetch: Fetch | None = None, *, tags: str | Collection[str] = "none", edition: str = UHD
) -> directdl.Plan:
    fetch = fetch or default_fetch
    _edition(edition)
    plan = _branch_plan(fetch, *_entry(fetch), tags, edition)
    assert plan is not None  # only a predownload can find nothing
    return plan


def resolve_predownload(
    fetch: Fetch | None = None, *, tags: str | Collection[str] = "none", edition: str = UHD
) -> directdl.Plan | None:
    """The next version's plan while Perfect World offers it ahead, else ``None`` (#2856)."""
    fetch = fetch or default_fetch
    _edition(edition)
    return _branch_plan(fetch, *_entry(fetch), tags, edition, ahead=True)


def _entry(fetch: Fetch) -> tuple[tuple[str, ...], str, str, set[str]]:
    roots, app_id, branch = _entry_config(fetch(ENTRY_CONFIG_URL, None))
    return roots, app_id, branch, {branch}


def _version_plan(
    fetch: Fetch,
    root: str,
    version: str,
    app_id: str,
    tags: str | Collection[str],
    edition: str,
) -> directdl.Plan:
    """The plan for ``version`` from the branch at ``root``."""
    archive = host_fetch(fetch, f"{root}/Version/Windows/version/{version}/ResList.bin.zip")
    container, patch_list = _manifest_zip(archive, "ResList.bin.zip")
    xml = decode_container(container, app_id)
    try:
        patches = decode_container(patch_list, app_id) if patch_list is not None else None
    except directdl.DirectError:
        patches = None  # a damaged patch list only means whole objects (#1961)
    return require_game(
        plan_from_xml(xml, root, version, patches=patches, tags=tags, edition=edition)
    )


def _branch_config(fetch: Fetch, root: str) -> ET.Element:
    return _xml(host_fetch(fetch, f"{root}/Version/Windows/config.xml"), "branch config")


def _live_version(branch_xml: ET.Element) -> str:
    version = _text(branch_xml, "ResVersion")
    if not _VERSION.fullmatch(version):
        raise directdl.DirectError("branch config has an invalid ResVersion")
    return version


def _target(
    fetch: Fetch, root: str, branch: str, branch_xml: ET.Element, edition: str, ahead: bool
) -> tuple[str, str] | None:
    """``(root, version)`` to install from the live branch, ``None`` when nothing is ahead.

    The other edition's branch is the live one's name with a suffix. It has a version of its
    own, which can differ from the UHD one (#2829).
    """
    host = root.rpartition("/")[0]
    suffix = _edition(edition)[1]
    offered = _pre_release(branch_xml, branch) if ahead else None
    if suffix:
        if ahead and offered is None:
            return None
        root, branch = root + suffix, branch + suffix
        branch_xml = _branch_config(fetch, root)
        if offered is not None:
            own = _pre_release(branch_xml, branch)
            if own is None:
                root = f"{host}/{offered[0]}{suffix}"
                return root, _live_version(_branch_config(fetch, root))
            offered = own
    if not ahead:
        return root, _live_version(branch_xml)
    return None if offered is None else (f"{host}/{offered[0]}", offered[1])


def _branch_plan(
    fetch: Fetch,
    roots: tuple[str, ...],
    app_id: str,
    branch: str,
    seen: set[str],
    tags: str | Collection[str],
    edition: str,
    *,
    ahead: bool = False,
) -> directdl.Plan | None:
    """The plan for ``branch``, from the first of ``roots`` that answers.

    ``ahead``: the version the live branch offers for predownload, ``None`` when it has none.

    The entry config's hosts serve the same tree, so a host that fails to answer is
    skipped for the next one (#1972) and the plan's URLs are the ones of the host that
    did answer. A handed-on branch names its own hosts; the same applies there.
    """
    errors: list[directdl.DirectError] = []
    for root in roots:
        try:
            branch_xml = _branch_config(fetch, root)
            nxt = _next_branch(branch_xml, branch)
            if nxt is None:
                target = _target(fetch, root, branch, branch_xml, edition, ahead)
                if target is None:
                    return None
                return _version_plan(fetch, *target, app_id, tags, edition)
            next_roots, next_app_id, next_branch = nxt
            if next_branch in seen:
                raise directdl.DirectError(f"branch configs loop back to {next_branch}")
            if len(seen) + 1 > MAX_BRANCH_HOPS + 1:
                raise directdl.DirectError("branch configs hand on too many times")
            return _branch_plan(
                fetch,
                next_roots,
                next_app_id,
                next_branch,
                seen | {next_branch},
                tags,
                edition,
                ahead=ahead,
            )
        except NoAnswer as exc:
            errors.append(exc.error)
    # No host answered: the first failure, as a single-host resolve would report it.
    raise errors[0]
