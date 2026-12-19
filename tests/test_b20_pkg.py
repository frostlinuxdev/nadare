# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""Regression guards for the b20 packaging follow-ups (#38, #141, #181, #257,
#588, #599). Static checks on the recipes, plus one close reading of each unit."""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _text(rel: str) -> str:
    return (_REPO_ROOT / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# #38 - the optional units stay system units that read a root-only env file
# ---------------------------------------------------------------------------
class TestMaintainerUnits:
    def test_the_pin_unit_still_reads_its_root_only_environment_file(self):
        # A `systemctl --user` unit cannot read a root-owned env file (mode 600); it has to
        # run as a system unit with User= set.
        service = _text("packaging/systemd/nadare-pin-publisher.service")
        assert "EnvironmentFile=-/etc/nadare-pin-publisher.env" in service
        assert "WantedBy=default.target" not in service



# ---------------------------------------------------------------------------
# #141 — the DXVK present-timing workaround is automatic now
# ---------------------------------------------------------------------------
def test_troubleshooting_does_not_tell_users_to_set_dxvk_config_by_hand():
    doc = _text("docs/TROUBLESHOOTING.md")
    row = next(line for line in doc.splitlines() if "DXVK 3.1.1" in line)
    assert "automatically" in row  # the catalog games need no profile edit
    assert "sets `DXVK_CONFIG`" in row or "sets DXVK_CONFIG" in row


# ---------------------------------------------------------------------------
# #181 — zsync metadata next to the AppImage when zsyncmake is available
# ---------------------------------------------------------------------------
def test_appimage_build_writes_zsync_metadata_when_the_tool_exists():
    script = _text("scripts/build_appimage.sh")
    assert "zsyncmake" in script
    assert ".zsync" in script


# ---------------------------------------------------------------------------
# #257 — CI rebuilds the CZN stub and compares it with the committed binary
# ---------------------------------------------------------------------------
class TestStubIsRebuiltInCI:
    def test_workflow_builds_the_stub_and_compares_it(self):
        for rel in (".github/workflows/ci.yml", ".forgejo/workflows/ci.yml"):
            text = _text(rel)
            assert "build_stub_go.sh" in text, rel
            assert "czn_pcsdk_stub.exe" in text, rel
            assert "cmp " in text or "sha256sum" in text, rel


# ---------------------------------------------------------------------------
# #588 — a scheduled dependency audit
# ---------------------------------------------------------------------------
class TestDependencyAudit:
    def test_workflow_runs_a_scheduled_audit(self):
        for rel in (".github/workflows/ci.yml", ".forgejo/workflows/ci.yml"):
            text = _text(rel)
            assert "schedule:" in text, rel
            assert "pip-audit" in text, rel


# ---------------------------------------------------------------------------
# #599 — packaging artefacts match what they ship
# ---------------------------------------------------------------------------
class TestPackagingArtefacts:


    def test_metainfo_has_the_appstream_identity_fields(self):
        meta = _text("packaging/flatpak/io.github.frostlinuxdev.Nadare.metainfo.xml")
        assert '<url type="homepage">' in meta
        assert "<developer" in meta

    def test_appimage_stages_the_metainfo(self):
        script = _text("scripts/build_appimage.sh")
        assert "metainfo" in script
        assert "usr/share/metainfo" in script


# ---------------------------------------------------------------------------
# #185 / #190 — one packaging doc, with the update-owner table
# ---------------------------------------------------------------------------
class TestPackagingDoc:
    def test_doc_exists_with_the_channel_table(self):
        doc = _text("docs/PACKAGING.md")
        for channel in ("AppImage", "Flatpak", "AUR"):
            assert channel in doc
        # Only Flatpak, AppImage and AUR ship: no .deb channel, no builder.
        assert "| `.deb` |" not in doc and "build_deb" not in doc
        assert not (_REPO_ROOT / "scripts/build_deb.sh").exists()
        assert "NADARE_MANAGED_UPDATES" in doc
        assert "docs/PACKAGING.md" not in _text("docs/PACKAGING.md")  # no self-link



def test_aur_recipe_version_is_consistent_across_pkgbuild_and_srcinfo():
    """The digest cannot be regenerated offline; at least keep the two files in step."""
    pkgbuild = _text("packaging/aur/nadare-bin/PKGBUILD")
    match = re.search(r"^pkgver=(.+)$", pkgbuild, re.M)
    assert match is not None
    assert f"pkgver = {match.group(1)}" in _text("packaging/aur/nadare-bin/.SRCINFO")
    assert 'provides=("${_pkgname}=${pkgver}")' in pkgbuild


_AUR_PKGBUILD = "packaging/aur/nadare-bin/PKGBUILD"
_AUR_SRCINFO = "packaging/aur/nadare-bin/.SRCINFO"


def _aur_optdepends() -> list[str]:
    text = _text(_AUR_PKGBUILD)
    block = re.search(r"^optdepends=\((.*?)^\)$", text, re.M | re.S)
    assert block is not None
    return re.findall(r"'([^']+)'", block.group(1))


def _aur_depends() -> list[str]:
    text = _text(_AUR_PKGBUILD)
    block = re.search(r"^depends=\((.*?)^\)$", text, re.M | re.S)
    assert block is not None
    return re.findall(r"'([^']+)'", block.group(1))


def test_aur_optdepends_match_the_current_code():
    deps = _aur_optdepends()
    names = {dep.split(":", 1)[0].strip() for dep in deps}
    assert {"umu-launcher", "wine", "mingw-w64-gcc", "7zip", "bubblewrap",
            "gnome-keyring", "kwallet", "vulkan-tools", "mangohud", "xdg-utils",
            "xdg-user-dirs", "polkit", "xdelta3", "python-gobject",
            "webkit2gtk-4.1"} <= names
    # Features removed in code: FGO/lepton (podman) and the retired C CZN stub; p7zip
    # is no longer an Arch package (7zip is).
    assert "podman" not in names
    assert "p7zip" not in names
    by_name = {dep.split(":", 1)[0].strip(): dep.split(":", 1)[1].strip() for dep in deps}
    assert "Silver Palace" in by_name["mingw-w64-gcc"]
    assert "Chaos Zero Nightmare" not in by_name["mingw-w64-gcc"]
    assert "PCSDK" not in by_name["mingw-w64-gcc"]
    for dep in deps:
        assert dep.split(":", 1)[1].strip()


def test_aur_srcinfo_matches_the_pkgbuild():
    pkgbuild = _text(_AUR_PKGBUILD)
    srcinfo = _text(_AUR_SRCINFO)
    assert 'provides=("${_pkgname}=${pkgver}")' in pkgbuild
    for dep in _aur_depends():
        assert f"\tdepends = {dep}" in srcinfo
    for dep in _aur_optdepends():
        assert f"\toptdepends = {dep}" in srcinfo
    assert "\toptdepends = podman" not in srcinfo
    match = re.search(r"^sha256sums=\('([0-9a-f]+)'\)$", pkgbuild, re.M)
    assert match is not None
    assert f"\tsha256sums = {match.group(1)}" in srcinfo


def test_aur_package_installs_the_bundle_metadata_paths():
    pkgbuild = _text(_AUR_PKGBUILD)
    # The AppImage ships these names (stage_appimage_metadata.sh), not the old ones.
    assert "usr/share/applications/io.github.frostlinuxdev.Nadare.desktop" in pkgbuild
    assert "usr/share/applications/nadare.desktop" not in pkgbuild
    assert "usr/share/icons/hicolor/scalable/apps/nadare.svg" in pkgbuild
    assert "usr/share/metainfo/io.github.frostlinuxdev.Nadare.appdata.xml" in pkgbuild


# ---------------------------------------------------------------------------
# review wave 3: findings fixed in b20
# ---------------------------------------------------------------------------
class TestReviewFixes:


    def test_both_scheduled_jobs_can_be_started_by_hand(self):
        for rel in (".github/workflows/ci.yml", ".forgejo/workflows/ci.yml"):
            text = _text(rel)
            audit = text[text.index("\n  audit:") :]
            assert "workflow_dispatch" in audit.split("runs-on")[0], rel

    def test_a_scheduled_run_does_not_share_a_cancel_group_with_pushes(self):
        for rel in (".github/workflows/ci.yml", ".forgejo/workflows/ci.yml"):
            text = _text(rel)
            group = text[text.index("concurrency:") : text.index("cancel-in-progress")]
            assert "github.event_name" in group, rel

    def test_the_licence_claim_matches_what_the_bundle_ships(self):
        doc = _text("docs/PACKAGING.md")
        assert "carries only Nadare's `LICENSE`" not in doc
        assert "7-Zip" in doc

    def test_the_dxvk_row_names_where_the_default_applies(self):
        row = next(
            line for line in _text("docs/TROUBLESHOOTING.md").splitlines() if "DXVK 3.1.1" in line
        )
        assert "every Wine/Proton profile" not in row
        assert "Wine / Proton game" not in row  # own games are gone (no hand-set step)

    def test_the_packaging_doc_does_not_point_at_a_privacy_section_that_is_not_there(self):
        assert "described in [PRIVACY.md]" not in _text("docs/PACKAGING.md")
