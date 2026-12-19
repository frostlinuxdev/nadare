# SPDX-License-Identifier: GPL-3.0-or-later
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QTreeWidgetItem

from nadare.core import logview, timeline
from nadare.gui.logs_dialog import LogsDialog


@pytest.mark.parametrize("key", ["session", "sid", "secret_key", "auth"])
def test_session_fields(key):
    assert "private!" not in logview.redacted(f"{key}=private! outside=normal")


def test_address_ports():
    text = logview.redacted("1.2.3.4:443 [2606:4700::1111]:8443 version 1.2.3.4 12:34:56")
    assert text == "<ip>:443 <ip>:8443 version 1.2.3.4 12:34:56"


def test_run_output():
    text = logview.redacted("game uid=12345 name=SomePlayer\nname=ordinary Steam Deck")
    assert "12345" not in text and "SomePlayer" not in text
    assert "name=ordinary Steam Deck" in text


@pytest.mark.parametrize("surface", ["json", "copy", "tree"])
def test_attachment_paths(surface, qapp, tmp_path):
    name = "NTE/918273645/Player-uid_123456789.log"
    event = timeline.TimelineEvent(
        datetime.now(UTC),
        None,
        1,
        "nte",
        None,
        "launch",
        "game:" + name,
        "info",
        "attachment",
        name,
        attachment=Path(name),
    )
    if surface == "json":
        text = str(event.to_dict(redact=True))
        assert name in str(event.to_dict())
    elif surface == "copy":
        text = timeline.render_timeline_text(
            timeline.GameTimeline("nte", (), (event,)), redact=True
        )
    else:
        dialog = LogsDialog(["nte"], directory=tmp_path, follow=False)
        parent = QTreeWidgetItem()
        text = dialog._add_attachment_item(parent, event, redact=True).text(0)
        dialog.close()
    assert "Player" in text
    assert "918273645" not in text and "123456789" not in text


@pytest.mark.parametrize("follow", [False, True])
def test_filtered_cli_and_follow(tmp_path, monkeypatch, capsys, follow):
    import argparse

    from nadare import logs_cli

    parser = argparse.ArgumentParser()
    logs_cli.add_arguments(parser)
    args = parser.parse_args(["timeline", "--level", "info", "--detailed"])
    args.follow = follow
    name = "918273645/Player-uid_123456789.log"
    event = timeline.TimelineEvent(
        datetime.now(UTC),
        None,
        1,
        "nte",
        None,
        "launch",
        "game:" + name,
        "info",
        "attachment",
        name,
        attachment=Path(name),
    )
    pending = [timeline.GameTimeline("nte", (), (event,))]
    if follow:
        pending.append(timeline.GameTimeline("nte", ()))

    def tick(seconds):
        if not pending:
            raise KeyboardInterrupt

    monkeypatch.setattr(logs_cli.time, "sleep", tick)
    monkeypatch.setattr(timeline, "build_timeline", lambda *a, **kw: pending.pop())
    assert logs_cli._run_timeline(args, None, tmp_path) == 0
    line = capsys.readouterr().out
    assert "Player" in line and "918273645" not in line and "123456789" not in line
