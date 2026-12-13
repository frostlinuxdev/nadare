# SPDX-License-Identifier: GPL-3.0-or-later
"""#2322 architecture 9 (part 1): only the app's own config drives the download budget.

``Config.load()`` attached the process-wide download limiter to whatever file it read,
and ``save()`` set the limit from whatever copy saved. Loading a second config (the
SteamGridDB key lookup, doctor, a migration) or a worker saving its own copy moved
the running app's speed limit. Now the app says which config owns the budget.
"""

from __future__ import annotations

import pytest

from nadare.core import transfer
from nadare.core.config import Config


@pytest.fixture(autouse=True)
def _fresh_limiter(monkeypatch):
    bucket = transfer.TokenBucket()
    monkeypatch.setattr(transfer, "limiter", bucket)
    return bucket


def _write(path, limit):
    cfg = Config.load(path)
    cfg.data["download_speed_limit"] = limit
    cfg.save()
    return cfg


def test_loading_a_config_leaves_the_budget_alone(tmp_path, _fresh_limiter):
    _write(tmp_path / "config.json", 7)
    assert _fresh_limiter.path is None
    assert _fresh_limiter.limit_mb_s == 0


def test_the_owner_attaches_and_sets_the_limit(tmp_path, _fresh_limiter):
    _write(tmp_path / "config.json", 7)
    cfg = Config.load(tmp_path / "config.json")
    cfg.use_download_budget()
    assert _fresh_limiter.path == tmp_path / "config.json.download-budget"
    assert _fresh_limiter.limit_mb_s == 7


def test_a_second_config_cannot_move_the_running_limit(tmp_path, _fresh_limiter):
    _write(tmp_path / "config.json", 7)
    app = Config.load(tmp_path / "config.json")
    app.use_download_budget()
    other = Config.load(tmp_path / "other.json")
    other.data["download_speed_limit"] = 1
    other.save()
    assert _fresh_limiter.limit_mb_s == 7
    assert _fresh_limiter.path == tmp_path / "config.json.download-budget"


def test_a_worker_copy_saving_does_not_set_the_limit(tmp_path, _fresh_limiter):
    app = _write(tmp_path / "config.json", 7)
    app.use_download_budget()
    worker = Config(path=app.path, data={**app.data, "download_speed_limit": 2})
    worker.save()
    assert _fresh_limiter.limit_mb_s == 7


def test_settings_on_the_owner_still_change_the_live_limit(tmp_path, _fresh_limiter):
    app = _write(tmp_path / "config.json", 7)
    app.use_download_budget()
    with app.edit_settings() as draft:
        draft.settings["download_speed_limit"] = 3
    assert _fresh_limiter.limit_mb_s == 3


def test_the_cli_makes_its_config_the_owner(tmp_path, monkeypatch):
    from nadare import app

    _write(tmp_path / "config.json", 0)
    owned: list[Config] = []
    monkeypatch.setattr(Config, "use_download_budget", lambda self: owned.append(self))
    app.run_cli(["--config", str(tmp_path / "config.json"), "list"])
    assert len(owned) == 1
