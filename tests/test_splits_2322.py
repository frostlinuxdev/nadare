# SPDX-License-Identifier: GPL-3.0-or-later
"""Public module paths stay usable across the #2322 moves."""


def test_direct_download_types_and_progress(tmp_path):
    from nadare.core import direct_plan, direct_progress, directdl

    for name in ("Plan", "RemoteFile", "Archive", "Member", "PlanSize", "Packed", "FileChunk"):
        assert getattr(directdl, name) is getattr(direct_plan, name)
    assert directdl._OverallProgress is direct_progress._OverallProgress
    file = directdl.RemoteFile("a", "https://example.invalid/a", 4)
    plan = direct_plan.Plan("game", "1", files=(file,))
    assert directdl.plan_size(plan) == direct_plan.PlanSize(4, 4)
    (tmp_path / "a.part").write_bytes(b"a")
    events = []
    progress = direct_progress._OverallProgress([file], events.append)
    progress.count_parts([file], tmp_path)
    progress.finished(file)
    progress.flush()
    assert progress.fetched == 3
    assert events[-1].progress == 1
