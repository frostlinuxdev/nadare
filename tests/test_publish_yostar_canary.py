# SPDX-License-Identifier: GPL-3.0-or-later
"""#2547: a Yostar tag that keeps being skipped must turn the heartbeat down.

The generator skips a tag it cannot build and keeps the published entry, so the
run succeeds; without a counter a stuck tag stays silent for days.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _module():
    spec = importlib.util.spec_from_file_location(
        "publish_index_canary", _REPO_ROOT / "scripts" / "publish_index.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _generator_builds(monkeypatch, module, tags):
    """The generator run writes an entry for each of ``tags`` and nothing else."""

    def run(cmd, **kwargs):
        out = Path(cmd[cmd.index("--out") + 1])
        index = {}
        for tag in tags:
            (out / f"{tag}.json").write_text(json.dumps({"files": [{"path": tag}]}))
            index[tag] = {"version": "2", "url": f"{tag}.json"}
        (out / "index.json").write_text(json.dumps(index))

    monkeypatch.setattr(
        module,
        "subprocess",
        types.SimpleNamespace(run=run, CalledProcessError=subprocess.CalledProcessError),
    )


def _generator_has_nothing(monkeypatch, module):
    def run(cmd, **kwargs):
        raise subprocess.CalledProcessError(module.NOTHING_TO_GENERATE, cmd)

    monkeypatch.setattr(
        module,
        "subprocess",
        types.SimpleNamespace(run=run, CalledProcessError=subprocess.CalledProcessError),
    )


def _published(tmp_path, tags):
    out = tmp_path / "yostar"
    out.mkdir()
    index = {}
    for tag in tags:
        (out / f"{tag}.json").write_text("{}")
        index[tag] = {"version": "1", "url": f"{tag}.json", "sha256": "x"}
    (out / "index.json").write_text(json.dumps(index))
    return out


def _canaries(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("CANARY:")]


def test_a_tag_skipped_three_runs_in_a_row_prints_a_canary(monkeypatch, tmp_path, capsys):
    module = _module()
    out = _published(tmp_path, ["GameA_EN", "GameB_EN"])
    state = tmp_path / "state" / "yostar-failures.json"
    _generator_builds(monkeypatch, module, ["GameA_EN"])
    for _ in range(2):
        module.publish_yostar(out, {}, failures_state=state, fail_threshold=3)
    assert _canaries(capsys) == []
    module.publish_yostar(out, {}, failures_state=state, fail_threshold=3)
    canaries = _canaries(capsys)
    assert len(canaries) == 1
    assert "GameB_EN" in canaries[0] and "3 runs" in canaries[0]
    assert "GameA_EN" not in canaries[0]


def test_a_tag_that_refreshes_again_resets_its_count(monkeypatch, tmp_path, capsys):
    module = _module()
    out = _published(tmp_path, ["GameA_EN", "GameB_EN"])
    state = tmp_path / "state" / "yostar-failures.json"
    _generator_builds(monkeypatch, module, ["GameA_EN"])
    for _ in range(2):
        module.publish_yostar(out, {}, failures_state=state, fail_threshold=3)
    _generator_builds(monkeypatch, module, ["GameA_EN", "GameB_EN"])
    module.publish_yostar(out, {}, failures_state=state, fail_threshold=3)
    _generator_builds(monkeypatch, module, ["GameA_EN"])
    for _ in range(2):
        module.publish_yostar(out, {}, failures_state=state, fail_threshold=3)
    assert _canaries(capsys) == []


def test_an_all_skipped_run_counts_for_every_published_tag(monkeypatch, tmp_path, capsys):
    module = _module()
    out = _published(tmp_path, ["GameA_EN", "GameB_EN"])
    state = tmp_path / "state" / "yostar-failures.json"
    _generator_has_nothing(monkeypatch, module)
    for _ in range(3):
        assert module.publish_yostar(out, {}, failures_state=state, fail_threshold=3) is False
    canaries = _canaries(capsys)
    assert len(canaries) == 2
    assert "GameA_EN" in canaries[0] and "GameB_EN" in canaries[1]


def test_main_counts_yostar_skips_under_the_state_dir(monkeypatch, tmp_path, capsys):
    module = _module()
    index = tmp_path / "index"
    index.mkdir()
    _published(index, ["GameB_EN"])
    _generator_builds(monkeypatch, module, [])
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    skips = ["--skip-czn", "--skip-webview2", "--skip-vcredist", "--skip-silverpalace"]
    for _ in range(3):
        module.main(["--index", str(index), *skips])
    assert (tmp_path / "xdg" / "nadare-index" / "yostar-failures.json").exists()
    assert any("GameB_EN" in line for line in _canaries(capsys))


def test_an_unwritable_count_file_does_not_fail_the_run(monkeypatch, tmp_path, capsys):
    # #2547: the refresh service sees the home folder read-only unless the state
    # folder already exists; the counter is a side channel and must not stop a publish.
    module = _module()
    out = _published(tmp_path, ["GameA_EN", "GameB_EN"])
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    _generator_builds(monkeypatch, module, ["GameA_EN"])
    # Each run finishes; only the first has anything new to publish.
    results = [
        module.publish_yostar(
            out, {}, failures_state=blocker / "yostar-failures.json", fail_threshold=1
        )
        for _ in range(3)
    ]
    assert results == [True, False, False]
    captured = capsys.readouterr()
    assert "could not record" in captured.err
    # The skip is still reported for this run.
    canaries = [line for line in captured.out.splitlines() if line.startswith("CANARY:")]
    assert any("GameB_EN" in line for line in canaries)
