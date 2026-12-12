# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 1 (rest): background readers get a detached config.

The quality-cleanup thread built its backend on the live ``Config``, so measuring the
old WuWa tiers read a profile a Settings save could be rewriting in place. It now gets
``Config.snapshot()``, a deep copy taken under the config lock, like the other places
that made one by hand.
"""

from __future__ import annotations

import threading
import types

from nadare.core import backends as core_backends
from nadare.core.config import Config
from nadare.gui.main_window_parts import cleanup


def test_a_snapshot_is_a_detached_deep_copy(tmp_path):
    cfg = Config(path=tmp_path / "config.json", data={"profiles": {"a": {"extra_env": {"X": "1"}}}})
    snap = cfg.snapshot()
    assert snap.path == cfg.path
    assert snap.data == cfg.data
    snap.profiles["a"]["extra_env"]["X"] = "2"
    snap.data["language"] = "fr"
    assert cfg.profiles["a"]["extra_env"]["X"] == "1"
    assert "language" not in cfg.data


def test_a_snapshot_waits_for_a_save_in_progress(tmp_path):
    cfg = Config(path=tmp_path / "config.json", data={"profiles": {}})
    done: list[Config] = []
    with cfg.locked():
        thread = threading.Thread(target=lambda: done.append(cfg.snapshot()))
        thread.start()
        thread.join(0.2)
        assert not done  # still waiting for the lock
    thread.join(5)
    assert done


def test_the_quality_cleanup_thread_reads_a_snapshot(tmp_path, monkeypatch):
    live = Config(
        path=tmp_path / "config.json", data={"profiles": {"wuwa": {"backend": "direct-wuwa"}}}
    )
    given: list[Config] = []

    class Backend:
        def other_quality_folders(self):
            return []

    monkeypatch.setattr(
        core_backends, "get", lambda kind: types.SimpleNamespace(other_quality_folders=None)
    )
    monkeypatch.setattr(
        core_backends, "create", lambda name, config, **kw: given.append(config) or Backend()
    )
    started: list[threading.Thread] = []
    real_thread = threading.Thread

    def thread(*args, **kwargs):
        made = real_thread(*args, **kwargs)
        started.append(made)
        return made

    monkeypatch.setattr(cleanup.threading, "Thread", thread)
    window = types.SimpleNamespace(config=live, quality_cleanup_ready=None)
    cleanup.CleanupMixin._maybe_offer_quality_cleanup(window, "wuwa")
    for made in started:
        made.join(5)
    assert len(given) == 1
    assert given[0] is not live
    assert given[0].data == live.data
