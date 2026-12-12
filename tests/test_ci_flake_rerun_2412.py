# SPDX-License-Identifier: GPL-3.0-or-later
"""CI reruns a failed test once only when it is on the reviewed flaky list (#2412).

A few timing tests fail on loaded runners and pass on a rerun; rerunning the whole job cost
10-15 minutes per PR. ``scripts/ci_flake_rerun.py`` reads the run's JUnit report: when every
failure is listed in ``ci/flaky-tests.txt`` it reruns those tests once, serially, and the job
passes only if they pass. Any other failure, a missing report or a crash fails the job as before.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_flake_rerun.py"
LIST = ROOT / "ci" / "flaky-tests.txt"


def _junit(path: Path, cases: list[tuple[str, str, str]]) -> Path:
    """cases: (classname, name, outcome) with outcome pass, failure or error."""
    body = []
    for classname, name, outcome in cases:
        inner = "" if outcome == "pass" else f'<{outcome} message="boom">trace</{outcome}>'
        body.append(
            f'<testcase classname="{classname}" name="{name}" time="0.1">{inner}</testcase>'
        )
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">'
        + "".join(body)
        + "</testsuite></testsuites>"
    )
    return path


def _run(tmp_path: Path, junit: Path, *, flaky: str, rerun_exit: int = 0, first_exit: int = 1):
    listfile = tmp_path / "flaky.txt"
    listfile.write_text(flaky)
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "fake_pytest.py"
    fake.write_text(
        "import sys\n"
        f"open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.exit({rerun_exit})\n"
    )
    r = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(first_exit),
            str(junit),
            "--list",
            str(listfile),
            "--root",
            str(ROOT),
            "--pytest",
            f"{sys.executable} {fake}",
        ],
        capture_output=True,
        text=True,
    )
    return r, (calls.read_text().splitlines() if calls.exists() else [])


PACK = ("tests.test_pack_pipeline", "test_ten_packs_overlap_download_and_unpack_time")
PACK_ID = "tests/test_pack_pipeline.py::test_ten_packs_overlap_download_and_unpack_time"


def test_a_listed_failure_is_rerun_once_and_its_pass_passes_the_job(tmp_path):
    junit = _junit(tmp_path / "j.xml", [(*PACK, "failure"), ("tests.test_eta", "test_x", "pass")])
    r, calls = _run(tmp_path, junit, flaky=PACK_ID + "\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(calls) == 1 and PACK_ID in calls[0]
    assert "-p no:xdist" in calls[0]
    assert "::warning::" in r.stdout and PACK_ID in r.stdout


def test_a_listed_test_that_fails_again_fails_the_job(tmp_path):
    junit = _junit(tmp_path / "j.xml", [(*PACK, "failure")])
    r, calls = _run(tmp_path, junit, flaky=PACK_ID + "\n", rerun_exit=1)
    assert r.returncode == 1
    assert len(calls) == 1


def test_an_unlisted_failure_fails_without_a_rerun(tmp_path):
    junit = _junit(
        tmp_path / "j.xml", [(*PACK, "failure"), ("tests.test_eta", "test_calc", "failure")]
    )
    r, calls = _run(tmp_path, junit, flaky=PACK_ID + "\n")
    assert r.returncode == 1
    assert calls == []
    assert "tests/test_eta.py::test_calc" in r.stdout


def test_a_whole_file_entry_covers_its_tests_and_classes(tmp_path):
    junit = _junit(
        tmp_path / "j.xml",
        [
            ("tests.test_userns_play_now", "test_close_runs_nothing", "error"),
            ("tests.test_userns_play_now.TestX", "test_y[a-b]", "failure"),
        ],
    )
    r, calls = _run(tmp_path, junit, flaky="# comment\ntests/test_userns_play_now.py\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tests/test_userns_play_now.py::test_close_runs_nothing" in calls[0]
    assert "tests/test_userns_play_now.py::TestX::test_y[a-b]" in calls[0]


def test_an_exit_other_than_test_failures_is_passed_through(tmp_path):
    junit = _junit(tmp_path / "j.xml", [(*PACK, "failure")])
    r, calls = _run(tmp_path, junit, flaky=PACK_ID + "\n", first_exit=2)
    assert r.returncode == 2
    assert calls == []


def test_a_missing_report_fails(tmp_path):
    r, calls = _run(tmp_path, tmp_path / "none.xml", flaky=PACK_ID + "\n")
    assert r.returncode == 1
    assert calls == []


def test_a_failed_run_with_no_failed_case_fails(tmp_path):
    junit = _junit(tmp_path / "j.xml", [("tests.test_eta", "test_x", "pass")])
    r, calls = _run(tmp_path, junit, flaky=PACK_ID + "\n")
    assert r.returncode == 1
    assert calls == []


def test_too_many_failures_are_not_a_flake(tmp_path):
    cases = [("tests.test_userns_play_now", f"test_{i}", "failure") for i in range(6)]
    junit = _junit(tmp_path / "j.xml", cases)
    r, calls = _run(tmp_path, junit, flaky="tests/test_userns_play_now.py\n")
    assert r.returncode == 1
    assert calls == []


def test_every_listed_entry_names_a_real_test_file():
    entries = [
        line.strip()
        for line in LIST.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert entries
    for entry in entries:
        assert (ROOT / entry.split("::")[0]).is_file(), entry


def test_both_ci_files_hand_a_failed_test_step_to_the_rerun():
    for rel in (".github/workflows/ci.yml", ".forgejo/workflows/ci.yml"):
        text = (ROOT / rel).read_text()
        assert "--junitxml=" in text, rel
        assert "scripts/ci_flake_rerun.py" in text, rel
