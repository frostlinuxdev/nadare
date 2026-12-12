# SPDX-License-Identifier: GPL-3.0-or-later
"""Each launch keeps its own umu setup failure reason (#2322 architecture 9).

The reason lived in one module global: a second launch that set umu up meanwhile cleared
it, and the first one then showed the generic hint without its cause.
"""

from __future__ import annotations

import threading

import pytest

from nadare.core import umu


def test_a_parallel_success_does_not_clear_this_launchs_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(umu, "managed", lambda: None)
    monkeypatch.setattr(umu, "_bundled_archive", lambda: None)
    monkeypatch.setattr(umu, "system", lambda name: None)
    failed = threading.Event()
    other_done = threading.Event()

    def ensure_managed(**kw):
        if threading.current_thread().name == "failing":
            raise umu.UmuError("python3 is missing")
        return "/x/umu-run"

    monkeypatch.setattr(umu, "ensure_managed", ensure_managed)
    seen: dict[str, str] = {}

    def failing() -> None:
        assert umu.resolve(None, allow_download=True) is None
        failed.set()
        other_done.wait(5)
        seen["message"] = umu.unavailable_message()

    def succeeding() -> None:
        failed.wait(5)
        assert umu.resolve(None, allow_download=True) == "/x/umu-run"
        other_done.set()

    threads = [
        threading.Thread(target=failing, name="failing"),
        threading.Thread(target=succeeding, name="succeeding"),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert "python3 is missing" in seen["message"]


def test_a_success_on_the_same_thread_clears_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(umu, "managed", lambda: None)
    monkeypatch.setattr(umu, "_bundled_archive", lambda: None)
    monkeypatch.setattr(umu, "system", lambda name: None)
    answers = iter([umu.UmuError("disk full"), "/x/umu-run"])

    def ensure_managed(**kw):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(umu, "ensure_managed", ensure_managed)
    assert umu.resolve(None, allow_download=True) is None
    assert "disk full" in umu.unavailable_message()
    assert umu.resolve(None, allow_download=True) == "/x/umu-run"
    assert umu.unavailable_message() == umu.UNAVAILABLE_HINT
