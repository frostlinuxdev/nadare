# SPDX-License-Identifier: GPL-3.0-or-later
"""CI must not start one pytest worker per core on the shared runner host.

Three Gitea runner jobs run at once on the runner host (12 cores, 62 GB). With ``-n auto`` each
job started a worker per core; on 2026-11-28 about 47 workers plus the host's own services ran
it out of memory and the OOM killer took down other work. A fixed small worker count keeps the
three jobs together near the core count.
"""

from __future__ import annotations

import re
from pathlib import Path

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_pytest_in_ci_uses_a_fixed_small_worker_count():
    runs = [line for line in CI.read_text().splitlines() if "python -m pytest" in line]
    assert runs, "no pytest step found"
    for line in runs:
        assert "-n auto" not in line, line
        match = re.search(r"-n (\d+)\b", line)
        if match:  # a step without -n runs serially, which is fine
            assert int(match.group(1)) <= 4, line
    assert any(re.search(r"-n \d+\b", line) for line in runs), "the main suite lost its -n"
