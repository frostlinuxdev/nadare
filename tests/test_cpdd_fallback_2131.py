# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Nadare contributors
"""#2131: a patch tool release that crashes at start is recorded and an older one is tried.

CPDD 0.6.22/0.6.23 exit with code 101 about 4 s after starting, before their window, without
changing a game file. Nadare now treats such a run as "crashed at start", records the version
and tries the next older release (at most 3), newest first. No network and no Wine here: the
release list, the download and the run are fakes.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from nadare.core import externalops, externalpatch
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled, Event

TOOL = externalpatch.CPDD_EN
REL = "AzurPromiliaJP_Data/.res/pkg/BundleFiles/a.r"
#: The message each retry shows, through the existing info line (#2131 point 2).
RETRY = "CPDD {old} crashed at start (code 101) without changing the game; trying {new}"


class FakeCtx:
    cancel = None

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)


class FakeBackend:
    """Runs nothing: each cached exe path names its release and decides what the run does."""

    kind = TOOL.kind

    def __init__(self, root: Path, outcomes: dict[str, str] | None = None) -> None:
        self.root = root
        self.ctx = FakeCtx()
        #: tag -> "crash" (code 101, no change), "edit" (a change, exit 0), "noop" (exit 0),
        #: "edit-fail" (a change, exit 1), "cancel".
        self.outcomes = outcomes or {}
        self.ran: list[list[str]] = []
        self.said: list[str] = []
        self.cwd: Path | None = None

    def install_dir(self) -> Path:
        return self.root

    def prefix(self) -> Path:
        return self.root.parent / "prefix"

    def info(self, text: str) -> None:
        self.said.append(text)

    def run_in_prefix(self, args: list[str], cwd: Path, on_start=None) -> int:
        self.ran.append(args)
        self.cwd = cwd
        tag = Path(args[0]).parent.name
        if on_start is not None:
            on_start()
        outcome = self.outcomes.get(tag, "edit")
        if outcome == "crash":
            return 101
        if outcome == "cancel":
            raise Cancelled()
        if outcome == "noop":
            return 0
        if outcome == "edit-fail":
            (self.root / REL).write_bytes(b"half applied")
            return 1
        (self.root / REL).write_bytes(b"english from " + tag.encode())
        return 0


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    (root / ".nadare-version.json").write_text('{"version": "1.0.2", "game_tag": "AZUPRO_JP"}')
    return FakeBackend(root)


def _rel(tag: str) -> externalpatch.Release:
    return externalpatch.Release(
        tag=tag, exe_url="https://github.com/x/exe", sums_url="https://github.com/x/sums"
    )


def _releases(*tags: str) -> list[externalpatch.Release]:
    return [_rel(tag) for tag in tags]


def _fetch(tool, release, cache_dir, *, emit=None, cancel=None) -> Path:
    """Like fetch_exe's cached hit: one verified-looking exe per release folder."""
    path = Path(cache_dir) / release.tag / tool.exe_asset
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ " + release.tag.encode())
    return path


def _no_fetch(*_a, **_k):
    raise AssertionError("fetched while offline")


def _cache() -> Path:
    from nadare.core import paths

    return paths.cache_dir() / "external" / TOOL.id


def _run(backend, tags, outcomes, **kwargs):
    backend.outcomes = outcomes
    return externalops.run(
        backend,
        TOOL.id,
        consent=True,
        fetch_releases=lambda tool: _releases(*tags),
        fetch_exe=_fetch,
        **kwargs,
    )


def _tags_ran(backend) -> list[str]:
    return [Path(args[0]).parent.name for args in backend.ran]


def _version(tag: str) -> str:
    return tag.removeprefix(TOOL.tag_prefix)


# ---------------------------------------------------------------- 2. newest crashes, older works


def test_the_newest_crashing_at_start_falls_back_to_the_next_older(backend):
    record = _run(
        backend,
        ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21"),
        {"patcher-v0.6.23": "crash"},
    )
    assert record is not None and record.tag == "patcher-v0.6.22"
    assert _tags_ran(backend) == ["patcher-v0.6.23", "patcher-v0.6.22"]
    assert RETRY.format(old="0.6.23", new="0.6.22") in backend.said


def test_two_crashed_releases_in_a_row_use_the_third(backend):
    record = _run(
        backend,
        ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21", "patcher-v0.6.20"),
        {"patcher-v0.6.23": "crash", "patcher-v0.6.22": "crash"},
    )
    assert record is not None and record.tag == "patcher-v0.6.21"
    assert _tags_ran(backend) == ["patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21"]
    assert RETRY.format(old="0.6.23", new="0.6.22") in backend.said
    assert RETRY.format(old="0.6.22", new="0.6.21") in backend.said


def test_at_most_three_older_releases_are_tried(backend):
    tags = tuple(f"patcher-v0.6.{n}" for n in (29, 28, 27, 26, 25, 20))
    with pytest.raises(BackendError) as info:
        _run(backend, tags, {tag: "crash" for tag in tags})
    # The newest plus three older ones; the fifth is never fetched or run.
    assert _tags_ran(backend) == ["patcher-v0.6.29", "patcher-v0.6.28", "patcher-v0.6.27",
                                  "patcher-v0.6.26"]
    assert "0.6.26" in str(info.value)
    assert "0.6.25" not in str(info.value)


# ---------------------------------------------------------------- 5. every candidate crashed


def test_every_candidate_crashing_is_one_clear_error(backend):
    tags = ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21", "patcher-v0.6.20",
            "patcher-v0.6.19")
    with pytest.raises(BackendError) as info:
        _run(backend, tags, {tag: "crash" for tag in tags})
    message = str(info.value)
    assert "CPDD itself failed to start" in message
    for tag in tags[:4]:
        assert _version(tag) in message
    assert _version(tags[4]) not in message
    assert "unchanged" in message
    assert "newer CPDD release" in message
    assert externalpatch.load_record(backend.root, TOOL.id) is None
    # All four are recorded, so the next press does not crash them again.
    history = externalpatch.load_history(TOOL, _cache())
    assert set(history.bad) == set(tags[:4])


# ---------------------------------------------------------------- 1. the newest always goes first


def test_a_newest_release_that_works_has_no_fallback(backend):
    record = _run(
        backend,
        ("patcher-v0.6.23", "patcher-v0.6.22"),
        {},
    )
    assert record is not None and record.tag == "patcher-v0.6.23"
    assert _tags_ran(backend) == ["patcher-v0.6.23"]
    assert backend.said[-1].startswith("CPDD changed 1 game files")
    history = externalpatch.load_history(TOOL, _cache())
    assert history.bad == {}
    assert history.last_good == "patcher-v0.6.23"


# ---------------------------------------------------------------- 3. a bad version is skipped later


def test_a_version_recorded_bad_is_skipped_on_the_next_run(backend):
    first = _run(
        backend,
        ("patcher-v0.6.23", "patcher-v0.6.22"),
        {"patcher-v0.6.23": "crash"},
    )
    assert first is not None and first.tag == "patcher-v0.6.22"
    backend.ran.clear()
    backend.said.clear()
    (backend.root / REL).write_bytes(b"japanese")  # the translation is off again
    second = _run(
        backend,
        ("patcher-v0.6.23", "patcher-v0.6.22"),
        {"patcher-v0.6.23": "crash"},
    )
    assert second is not None and second.tag == "patcher-v0.6.22"
    assert _tags_ran(backend) == ["patcher-v0.6.22"]  # 0.6.23 is not crashed again
    assert not any("crashed at start" in line for line in backend.said)


def test_a_release_newer_than_the_bad_one_is_tried_first_and_unblocks_the_old(backend):
    # 0.6.23 crashed at start while it was the newest; upstream then shipped 0.6.24.
    externalpatch.save_history(
        TOOL,
        _cache(),
        externalpatch.ToolHistory(
            last_good="patcher-v0.6.22", bad={"patcher-v0.6.23": "patcher-v0.6.23"}
        ),
    )
    record = _run(
        backend,
        ("patcher-v0.6.24", "patcher-v0.6.23", "patcher-v0.6.22"),
        {"patcher-v0.6.24": "crash", "patcher-v0.6.23": "edit"},
    )
    # 0.6.24 is tried first; when it crashes, the old 0.6.23 is allowed again (not blocked).
    assert _tags_ran(backend) == ["patcher-v0.6.24", "patcher-v0.6.23"]
    assert record is not None and record.tag == "patcher-v0.6.23"


# ---------------------------------------------------------------- 6. what is not a crash


def test_a_failing_run_that_changed_files_is_not_a_crash(backend):
    with pytest.raises(BackendError) as info:
        _run(backend, ("patcher-v0.6.23", "patcher-v0.6.22"), {"patcher-v0.6.23": "edit-fail"})
    # Today's message stays; no older version is downloaded over it.
    assert _tags_ran(backend) == ["patcher-v0.6.23"]
    assert "exited with code 1 after changing 1 game files" in str(info.value)
    assert "Restore Japanese" in str(info.value)
    assert externalpatch.load_history(TOOL, _cache()).bad == {}


def test_a_failing_run_after_a_long_time_is_not_a_crash(tmp_path):
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")
    with pytest.raises(externalpatch.ExternalToolError) as info:
        externalpatch.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="patcher-v0.6.23",
            exe_sha256="ab" * 32,
            run_in_prefix=lambda args: 3,
            consent=True,
            game_build=None,
            # The command started two minutes ago: not a crash at start (#2131).
            started=lambda: time.monotonic() - 120,
        )
    assert not isinstance(info.value, externalpatch.ExternalToolCrashedAtStart)
    assert "exited with code 3" in str(info.value)


def test_a_cancel_from_the_player_is_not_a_crash(tmp_path):
    root = tmp_path / "game"
    (root / "AzurPromiliaJP_Data/.res/pkg/BundleFiles").mkdir(parents=True)
    (root / REL).write_bytes(b"japanese")

    def stopped(args):
        raise Cancelled()

    with pytest.raises(Cancelled):
        externalpatch.run_tool(
            TOOL,
            root,
            tmp_path / "x.exe",
            tag="patcher-v0.6.23",
            exe_sha256="ab" * 32,
            run_in_prefix=stopped,
            consent=True,
            game_build=None,
        )


# ---------------------------------------------------------------- 4. the last good is kept


def test_pruning_never_removes_the_last_good_version(tmp_path):
    cache = tmp_path / "cache"
    for tag in ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21"):
        (cache / tag).mkdir(parents=True)
        (cache / tag / "x").write_bytes(b"x")
    externalpatch.save_history(
        TOOL, cache, externalpatch.ToolHistory(last_good="patcher-v0.6.22",
                                               bad={"patcher-v0.6.23": "patcher-v0.6.23"})
    )
    externalpatch.prune_cache(TOOL, cache, keep="patcher-v0.6.23")
    assert sorted(p.name for p in cache.iterdir() if p.is_dir()) == [
        "patcher-v0.6.22",
        "patcher-v0.6.23",
    ]


def test_a_successful_older_run_is_the_last_good_and_the_crashed_one_goes(backend):
    for tag in ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21"):
        path = _cache() / tag / TOOL.exe_asset
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ " + tag.encode())
    record = _run(
        backend,
        ("patcher-v0.6.22", "patcher-v0.6.21"),
        {"patcher-v0.6.22": "crash"},
    )
    assert record is not None and record.tag == "patcher-v0.6.21"
    history = externalpatch.load_history(TOOL, _cache())
    assert history.last_good == "patcher-v0.6.21"
    assert history.bad == {"patcher-v0.6.22": "patcher-v0.6.22"}
    kept = {p.name for p in _cache().iterdir() if p.is_dir()}
    assert kept == {"patcher-v0.6.21"}


# ---------------------------------------------------------------- 4. offline


def _checked(tag: str) -> Path:
    path = _fetch(TOOL, _rel(tag), _cache())
    externalpatch._write_checked(path, externalpatch.sha256_file(path))
    return path


def _offline(tool):
    raise externalpatch.ReleaseLookupError(
        "could not look up the latest CPDD release: network is unreachable"
    )


def test_offline_prefers_the_last_good_and_skips_a_bad_copy(backend):
    _checked("patcher-v0.6.21")
    _checked("patcher-v0.6.22")
    _checked("patcher-v0.6.23")
    externalpatch.save_history(
        TOOL,
        _cache(),
        externalpatch.ToolHistory(
            last_good="patcher-v0.6.21", bad={"patcher-v0.6.23": "patcher-v0.6.23"}
        ),
    )
    record = externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline,
                             fetch_exe=_no_fetch)
    # The last good that started wins over a newer copy Nadare has never run.
    assert record is not None and record.tag == "patcher-v0.6.21"
    assert _tags_ran(backend) == ["patcher-v0.6.21"]

    # With no last good on record, the newest bad copy is still skipped. The first run pruned
    # the copies it did not use, so put them back first.
    (backend.root / REL).write_bytes(b"japanese")
    externalpatch.clear_record(backend.root, TOOL.id)
    _checked("patcher-v0.6.22")
    _checked("patcher-v0.6.23")
    externalpatch.save_history(
        TOOL, _cache(),
        externalpatch.ToolHistory(bad={"patcher-v0.6.23": "patcher-v0.6.23"}),
    )
    backend.ran.clear()
    record = externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline,
                             fetch_exe=_no_fetch)
    assert record is not None and record.tag == "patcher-v0.6.22"
    assert _tags_ran(backend) == ["patcher-v0.6.22"]


# ---------------------------------------------------------------- the record itself


def test_a_corrupt_record_file_is_ignored(backend):
    _cache().mkdir(parents=True, exist_ok=True)
    (_cache() / externalpatch.VERSIONS_NAME).write_text("{not json")
    assert externalpatch.load_history(TOOL, _cache()) == externalpatch.ToolHistory()
    record = _run(backend, ("patcher-v0.6.23", "patcher-v0.6.22"), {})
    assert record is not None and record.tag == "patcher-v0.6.23"
    assert _tags_ran(backend) == ["patcher-v0.6.23"]


def test_a_record_with_wrongly_shaped_entries_is_ignored(backend):
    _cache().mkdir(parents=True, exist_ok=True)
    (_cache() / externalpatch.VERSIONS_NAME).write_text(
        '{"last_good": 7, "bad": {"patcher-v0.6.23": [], "x": "patcher-v0.6.23"}}'
    )
    history = externalpatch.load_history(TOOL, _cache())
    assert history == externalpatch.ToolHistory()


# ---------------------------------------------------------------- neighbouring cases


def test_a_normal_run_of_the_newest_version_is_unchanged(backend):
    """The nearest case the change could break: the page still says what it did."""
    record = _run(backend, ("patcher-v0.6.23",), {})
    assert record is not None and record.tag == "patcher-v0.6.23"
    assert externalops.status(backend, TOOL.id) == "applied"
    done = [e.message for e in backend.ctx.events if e.kind == "done"]
    assert done == [
        "Translated with CPDD. Press Launch in Nadare to start the game; "
        "CPDD does not need to be open."
    ]


def test_offline_with_no_record_uses_the_newest_cached_copy_as_before(backend):
    _checked("patcher-v0.6.21")
    _checked("patcher-v0.6.22")
    record = externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline,
                             fetch_exe=_no_fetch)
    assert record is not None and record.tag == "patcher-v0.6.22"
    assert _tags_ran(backend) == ["patcher-v0.6.22"]


# ---------------------------------------------------------------- the undo before a switch (Part 7)


def _cpdd_in_place(root: Path) -> None:
    """Make CPDD's record read "in place", so a switch has to undo it first (Part 7)."""
    record = externalpatch.make_record(
        TOOL, root, tag="patcher-v0.6.20", exe_sha256="ab" * 32, changed=[REL], game_build=None
    )
    externalpatch.save_record(root, record)


def test_a_crashing_undo_before_a_switch_says_to_repair_and_try_again(backend):
    _cpdd_in_place(backend.root)
    backend.outcomes = {
        "patcher-v0.6.23": "crash",
        "patcher-v0.6.22": "crash",
        "patcher-v0.6.21": "crash",
        "patcher-v0.6.20": "crash",
    }
    tags = ("patcher-v0.6.23", "patcher-v0.6.22", "patcher-v0.6.21", "patcher-v0.6.20")
    with pytest.raises(BackendError) as info:
        externalops._run_windowed(
            backend,
            TOOL,
            backend.root,
            None,
            _fetch,
            then=externalpatch.TORIKUSHIII_EN,
            releases_fn=lambda tool: _releases(*tags),
        )
    message = str(info.value)
    assert "CPDD itself failed to start" in message
    assert "still in the game" in message
    assert "Verify or Repair files" in message
    assert "try the switch again" in message
    # The record is kept: the files are still CPDD's until a repair puts them back.
    assert externalpatch.load_record(backend.root, TOOL.id) is not None


def test_all_crashed_names_the_missing_native_dll():
    """When CPDD's native DLL could not be placed, the error says so (#2131)."""
    from nadare.core import externalops, externalpatch

    text = externalops._all_crashed(
        externalpatch.CPDD_EN, [("v0.6.23", 101)], missing=("d3dcompiler_47",)
    )
    assert "d3dcompiler_47.dll" in text
    assert "d3dcompiler_47.dll" not in externalops._all_crashed(
        externalpatch.CPDD_EN, [("v0.6.23", 101)]
    )


# ------------------------------------------- #2327: a broken setup is not a bad release

ALL = tuple(f"patcher-v0.6.{n}" for n in range(30, 17, -1))  # 0.6.30 .. 0.6.18, newest first


def _history(**kwargs) -> externalpatch.ToolHistory:
    return (
        externalpatch.load_history(TOOL, _cache())
        if not kwargs
        else externalpatch.ToolHistory(**kwargs)
    )


def test_the_last_good_release_crashing_blames_the_setup_not_the_release(backend):
    # 0.6.29 started here before; now everything exits at once (e.g. Wine refuses the prefix).
    externalpatch.save_history(TOOL, _cache(), _history(last_good="patcher-v0.6.29"))
    with pytest.raises(BackendError) as info:
        _run(backend, ALL[:5], {tag: "crash" for tag in ALL})
    message = str(info.value)
    # It stops at the release known to work: older ones would fail the same way.
    assert _tags_ran(backend) == ["patcher-v0.6.30", "patcher-v0.6.29"]
    assert "0.6.29 started here before" in message
    assert "Wine prefix" in message and "drive" in message
    assert "Rebuild Wine prefix" in message
    assert "unchanged" in message
    history = externalpatch.load_history(TOOL, _cache())
    assert history.bad == {}  # 0.6.30's crash in the same open is not held against it
    assert history.last_good == "patcher-v0.6.29"


def test_a_setup_failure_also_forgets_crashes_recorded_earlier(backend):
    externalpatch.save_history(TOOL, _cache(), _history(last_good="patcher-v0.6.25"))
    # First open: the newest four crash; 0.6.25 is not among them, so they are recorded.
    with pytest.raises(BackendError):
        _run(backend, ALL[:8], {tag: "crash" for tag in ALL})
    assert set(externalpatch.load_history(TOOL, _cache()).bad) == set(ALL[:4])
    backend.ran.clear()
    # Second open: those are skipped, and 0.6.25, known to work here, crashes too.
    with pytest.raises(BackendError) as info:
        _run(backend, ALL[:8], {tag: "crash" for tag in ALL})
    assert _tags_ran(backend) == ["patcher-v0.6.26", "patcher-v0.6.25"]
    assert "0.6.25 started here before" in str(info.value)
    assert externalpatch.load_history(TOOL, _cache()).bad == {}
    # Once the setup is fixed, the newest is tried again.
    backend.ran.clear()
    record = _run(backend, ALL[:8], {})
    assert record is not None and record.tag == "patcher-v0.6.30"


def test_offline_the_last_good_copy_crashing_is_not_recorded(backend):
    _checked("patcher-v0.6.27")
    externalpatch.save_history(TOOL, _cache(), _history(last_good="patcher-v0.6.27"))
    backend.outcomes = {"patcher-v0.6.27": "crash"}
    with pytest.raises(BackendError) as info:
        externalops.run(backend, TOOL.id, consent=True, fetch_release=_offline, fetch_exe=_no_fetch)
    assert "0.6.27 started here before" in str(info.value)
    history = externalpatch.load_history(TOOL, _cache())
    assert history.bad == {}
    assert history.last_good == "patcher-v0.6.27"


def test_with_no_release_known_to_work_crashes_are_still_recorded(backend):
    """#2131 unchanged: a first-time player whose newest releases crash steps back past them."""
    with pytest.raises(BackendError):
        _run(backend, ALL[:5], {tag: "crash" for tag in ALL[:4]})
    assert set(externalpatch.load_history(TOOL, _cache()).bad) == set(ALL[:4])


def test_crash_records_from_before_2327_have_no_date_and_no_longer_count(backend):
    """A b33 record (12 releases blamed during a broken setup) must not pin the player to 0.6.18."""
    _cache().mkdir(parents=True, exist_ok=True)
    (_cache() / externalpatch.VERSIONS_NAME).write_text(
        '{"last_good": "patcher-v0.6.18", "bad": {'
        + ", ".join(f'"{tag}": "patcher-v0.6.30"' for tag in ALL[:12])
        + "}}"
    )
    record = _run(backend, ALL, {})
    assert record is not None and record.tag == "patcher-v0.6.30"
    assert _tags_ran(backend) == ["patcher-v0.6.30"]


def test_a_crash_record_counts_for_three_days_then_the_release_is_tried_again(backend, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(externalpatch.time, "time", lambda: now)
    externalpatch.mark_crashed_at_start(TOOL, _cache(), "patcher-v0.6.30", newest="patcher-v0.6.30")
    history = externalpatch.load_history(TOOL, _cache())
    day = 24 * 3600
    assert history.skipped(TOOL, "patcher-v0.6.30", now=now + 3 * day - 60) == ("patcher-v0.6.30",)
    assert history.skipped(TOOL, "patcher-v0.6.30", now=now + 3 * day + 60) == ()
    monkeypatch.setattr(externalpatch.time, "time", lambda: now + 3 * day + 60)
    record = _run(backend, ALL[:3], {})
    assert record is not None and record.tag == "patcher-v0.6.30"


def test_a_release_that_works_again_loses_its_date_too(backend):
    externalpatch.mark_crashed_at_start(TOOL, _cache(), "patcher-v0.6.30", newest="patcher-v0.6.30")
    externalpatch.mark_good(TOOL, _cache(), "patcher-v0.6.30")
    history = externalpatch.load_history(TOOL, _cache())
    assert history.bad == {} and history.bad_at == {}
    assert history.last_good == "patcher-v0.6.30"
