# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""The index step that publishes Silver Palace's file list (#1979).

The list comes from a generator the index node keeps outside every checkout (it holds the
publisher's request material, which never enters the repo). The step only runs it, checks
its output with the client's own parser, and publishes the list with its SHA-256.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from nadare.core.sources import silverpalace as sp

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "publish_index.py"


@pytest.fixture(scope="module")
def pi():
    spec = importlib.util.spec_from_file_location("publish_index_sp", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def good_doc(version="1.0.0.0"):
    return {
        "schema": 1,
        "game_tag": "silverpalace",
        "version": version,
        "generated_at": "2026-12-11T12:00:00Z",
        "base_urls": ["https://sppkgprod.silverpalacegame.com/"],
        "files": [
            {
                "path": "SilverPalaceClient.exe",
                "size": 3,
                "md5": "0" * 32,
                "url": "cli/app/x/aa/base/SilverPalaceClient.exe",
            }
        ],
    }


def make_generator(folder: Path, doc=None, *, exit_code=0) -> Path:
    """A stand-in generator: writes ``doc`` as silverpalace.json and exits ``exit_code``."""
    folder.mkdir(parents=True, exist_ok=True)
    data = folder / "doc.json"
    data.write_text(json.dumps(doc if doc is not None else good_doc()))
    gen = folder / "generate"
    gen.write_text(
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        f"shutil.copy({str(data)!r}, out + '/silverpalace.json')\n"
        f"sys.exit({exit_code})\n"
    )
    gen.chmod(0o755)
    return gen


def env_with(gen: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("NADARE_SILVERPALACE_GENERATOR", None)
    if gen is not None:
        env["NADARE_SILVERPALACE_GENERATOR"] = str(gen)
    return env


def test_no_generator_on_this_node_skips_the_step(pi, tmp_path):
    out = tmp_path / "index" / "silverpalace"
    assert pi.publish_silverpalace(out, env_with(None)) is False
    assert not out.exists()


def test_the_list_is_published_with_its_sha256_and_the_client_loads_it(pi, tmp_path):
    out = tmp_path / "index" / "silverpalace"
    assert pi.publish_silverpalace(out, env_with(make_generator(tmp_path / "gen"))) is True
    index = json.loads((out / "index.json").read_text())
    raw = (out / "silverpalace.json").read_bytes()
    assert index == {
        "silverpalace": {
            "version": "1.0.0.0",
            "url": "silverpalace.json",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    }
    assert sp.load_manifest(str(out / "index.json")).version == "1.0.0.0"


def test_an_unchanged_second_run_changes_nothing(pi, tmp_path):
    out = tmp_path / "index" / "silverpalace"
    gen = make_generator(tmp_path / "gen")
    assert pi.publish_silverpalace(out, env_with(gen)) is True
    assert pi.publish_silverpalace(out, env_with(gen)) is False


def test_a_new_version_replaces_the_list(pi, tmp_path):
    out = tmp_path / "index" / "silverpalace"
    pi.publish_silverpalace(out, env_with(make_generator(tmp_path / "a")))
    assert pi.publish_silverpalace(
        out, env_with(make_generator(tmp_path / "b", good_doc("1.0.1.0")))
    )
    assert sp.load_manifest(str(out / "index.json")).version == "1.0.1.0"


@pytest.mark.parametrize(
    "doc, exit_code",
    [
        ({**good_doc(), "base_urls": ["https://example.com/"]}, 0),  # refused by the parser
        ({**good_doc(), "files": []}, 0),
        (good_doc("9.9.9.9"), 1),  # the generator failed
        (good_doc("9.9.9.9"), 2),  # the generator had nothing new
    ],
)
def test_a_failed_or_refused_run_keeps_the_published_list(pi, tmp_path, doc, exit_code):
    out = tmp_path / "index" / "silverpalace"
    pi.publish_silverpalace(out, env_with(make_generator(tmp_path / "good")))
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    bad = make_generator(tmp_path / "bad", doc, exit_code=exit_code)
    assert pi.publish_silverpalace(out, env_with(bad)) is False
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_a_generator_inside_the_checkout_is_refused(pi, tmp_path, monkeypatch, capsys):
    # The generator holds request material that must never live in the repo.
    inside = pi.REPO / "scripts" / "publish_index.py"
    out = tmp_path / "index" / "silverpalace"
    assert pi.publish_silverpalace(out, env_with(inside)) is False
    assert "outside" in capsys.readouterr().err
    assert not out.exists()


def test_a_relative_or_missing_generator_is_refused(pi, tmp_path, capsys):
    out = tmp_path / "index" / "silverpalace"
    assert pi.publish_silverpalace(out, env_with(Path("generate"))) is False
    assert pi.publish_silverpalace(out, env_with(tmp_path / "missing")) is False
    assert not out.exists()


def test_main_runs_the_step_and_can_skip_it(pi, tmp_path, monkeypatch):
    ran = []
    for name in ("publish_yostar", "publish_czn", "publish_webview2", "publish_vcredist"):
        monkeypatch.setattr(pi, name, lambda *a, **k: False)
    monkeypatch.setattr(pi, "publish_silverpalace", lambda out, env: ran.append(out) or True)
    assert pi.main(["--index", str(tmp_path / "idx")]) == 0
    assert ran == [tmp_path / "idx" / "silverpalace"]
    assert pi.main(["--index", str(tmp_path / "idx"), "--skip-silverpalace"]) == pi.UNCHANGED
    assert len(ran) == 1
