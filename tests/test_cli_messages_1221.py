# SPDX-License-Identifier: GPL-3.0-or-later
"""What the command line says about a game that is not installed or has a broken setting."""

from __future__ import annotations

import pytest

from nadare import app
from nadare.core.config import Config


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.json"
    cfg = Config.load(path)
    cfg.add_profile("ww", backend="direct-wuwa", install_dir=str(tmp_path / "ww"))
    cfg.save()
    return path


def test_login_names_the_game_that_was_asked_for(config_path, capsys) -> None:
    app.run_cli(["-c", str(config_path), "login", "-p", "ww"])
    text = "".join(capsys.readouterr())
    assert "Wuthering Waves logs in inside the game" in text
    assert "Arknights" not in text


@pytest.mark.parametrize("extra", [[], ["--quick"]])
def test_verify_says_not_installed_instead_of_damaged(config_path, capsys, extra) -> None:
    code = app.run_cli(["-c", str(config_path), "verify", "-p", "ww", *extra])
    text = "".join(capsys.readouterr())
    assert code == 1
    assert "Not installed. Run: nadare install -p ww" in text
    assert "integrity check failed" not in text
    assert "Rebuild" not in text


def test_verify_still_reports_an_install_that_lost_its_game_file(
    config_path, tmp_path, capsys
) -> None:
    cfg = Config.load(config_path)
    cfg.profile("ww")["installed_paths"] = {"install_dir": str(tmp_path / "ww")}
    cfg.save()
    assert app.run_cli(["-c", str(config_path), "verify", "-p", "ww"]) == 1
    assert "integrity check failed" in "".join(capsys.readouterr())


@pytest.mark.parametrize("bad", [5, ["x"], {"a": 1}, True])
def test_the_disk_report_survives_a_path_that_is_no_text(tmp_path, bad) -> None:
    cfg = Config.load(tmp_path / "config.json")
    cfg.add_profile("broken", backend="direct-wuwa")
    cfg.profile("broken").update(install_dir=bad, prefix=bad)
    assert app._disk_space_report(cfg)
