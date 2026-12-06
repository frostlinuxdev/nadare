# SPDX-License-Identifier: GPL-3.0-or-later
"""``--dist loadfile`` that survives a worker crash (tests/test_ci_loadfile_crash.py).

pytest-xdist 3.8's LoadFileScheduling.remove_node puts every file the dead worker held back
on the queue, finished ones included, with the test that crashed still marked unrun. The
replacement worker is then handed a finished file: it is sent no tests, never reports back,
and the controller waits until the CI step cutoff. A test ended by pytest-timeout (#2154) ends
its worker, so every hung test turned into a 99 % hang with no name.

Here only the unfinished tests of the files that were running go back, and the test that
crashed is marked done (xdist already reports it as failed), so it does not run again.
"""

from __future__ import annotations

from typing import Any

import pytest

try:
    from xdist.scheduler import LoadFileScheduling
except ImportError:  # xdist off (-p no:xdist, the lifecycle lane)
    LoadFileScheduling = None


if LoadFileScheduling is not None:

    class CrashSafeLoadFileScheduling(LoadFileScheduling):
        def remove_node(self, node: Any) -> str | None:
            workload = self.assigned_work.pop(node)
            pending = {scope: unit for scope, unit in workload.items() if not all(unit.values())}
            if not pending:
                return None
            crashitem = next(
                nodeid for unit in pending.values() for nodeid, done in unit.items() if not done
            )
            for scope, unit in pending.items():
                if crashitem in unit:
                    unit[crashitem] = True
                    if all(unit.values()):
                        del pending[scope]
                    break
            self.workqueue.update(pending)
            for other in self.assigned_work:
                self._reschedule(other)
            return crashitem


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config: Any, log: Any) -> Any:
    if LoadFileScheduling is None or config.getoption("dist", None) != "loadfile":
        return None
    return CrashSafeLoadFileScheduling(config, log)
