# SPDX-License-Identifier: GPL-3.0-or-later
"""Wait for one-shot background work a window started."""

from __future__ import annotations


def settle(app=None):
    """Let a check that runs off the GUI thread deliver its answer."""
    from PyQt6.QtCore import QCoreApplication, QThreadPool

    assert QThreadPool.globalInstance().waitForDone(5000)
    (app or QCoreApplication.instance()).processEvents()
