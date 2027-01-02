"""Foreman engine core: discovery, run state, the loop and the milestone body."""

import asyncio
import contextlib
import fcntl
import inspect
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.core.persistence as persistence
import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import MilestoneStatus

PROJECT = "demo"
# Hex letters, so that the upper-case form differs from the canonical one.
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EMPTY_SIGNAL = "No unprocessed milestones found. Exiting.\n"
SEED_WARNING = (
    "thread {thread} not found in {db_path} \N{EM DASH} seeding a new row "
    "(no Plan CLI seed for this UUID)"
)
REAL_REPOSITORY = persistence.ThreadRepository
FAILING = [
    MilestoneStatus.PHASE1_FAILED,
    MilestoneStatus.PHASE2_FAILED,
    MilestoneStatus.TIMEOUT,
]


def pause_banner(number: int, summary: str) -> str:
    return (
        f"===== FOREMAN PAUSED (operator review) \N{EM DASH} milestone {number} "
        f"===== {summary}. Milestone {number} is committed and the cursor advanced; "
        'read .ai/RETROSPECTIVE.md \N{SECTION SIGN} "Operator Review Requested" '
        f"for milestone {number}, act, and re-run the Foreman to resume from "
        f"milestone {number + 1}. ======"
    )


class MemoryRepository(REAL_REPOSITORY):
    """A repository over ``:memory:`` that records how it was used."""

    def __init__(self, db_path) -> None:
        super().__init__(db_path=":memory:")
        self.given_db_path = db_path
        self.closed = False
        self.statuses: list[str] = []
        self.created: list[str] = []

    async def create(self, uuid=None):
        self.created.append(uuid)
        return await super().create(uuid=uuid)

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self) -> None:
        self.closed = True
        await super().close()


class Harness:
    """One project under a temporary framework root, with both seams faked."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root = root
        self.project = root / "data" / PROJECT
        self.milestones = self.project / ".ai" / "milestones"
        self.milestones.mkdir(parents=True)
        self.state_path = self.project / ".ai" / "foreman_state.json"
        self.repos: list[MemoryRepository] = []
        self.calls: list[tuple[tuple, dict]] = []
        self.amends: list[tuple] = []
        self.outcomes: dict[int, MilestoneStatus] = {}
        self.reviews: dict[int, str] = {}
        self.amend_result: int | Exception = 0
        self.on_amend = None
        self.on_milestone = None

        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_model", lambda: "cfg-model"
        )
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_effort", lambda: None
        )
        monkeypatch.setattr(foreman.persistence, "ThreadRepository", self._repository)
        monkeypatch.setattr(foreman, "_run_milestone", self._run_milestone)
        monkeypatch.setattr(foreman, "_run_git_amend", self._run_git_amend)

    def _repository(self, db_path):
        self.repos.append(MemoryRepository(db_path))
        return self.repos[-1]

    async def _run_milestone(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        number, detail = args[0], args[10]
        if self.on_milestone:
            self.on_milestone(number)
        if number in self.reviews:
            detail["operator_review"] = self.reviews[number]
        return self.outcomes.get(number, MilestoneStatus.COMPLETE)

    async def _run_git_amend(self, project_path, logger):
        # Recorded first: an error later in this fake is swallowed by the loop.
        self.amends.append((project_path, logger))
        if self.on_amend:
            self.on_amend()
        if isinstance(self.amend_result, Exception):
            raise self.amend_result
        return self.amend_result

    def add_milestones(self, *numbers: int) -> None:
        for number in numbers:
            (self.milestones / f"MILESTONE_{number}.md").write_text("spec\n")

    def seed_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state))

    def state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def events(self, thread: str = THREAD) -> list[dict]:
        log = self.project / ".claude" / f"{thread}.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()]

    def ran(self) -> list[int]:
        return [args[0] for args, _ in self.calls]

    async def run(self, thread: str = THREAD, **kwargs) -> int:
        return await foreman.run_foreman(thread, PROJECT, **kwargs)


@pytest.fixture
def harness(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    return Harness(tmp_path, monkeypatch)


def records_at(caplog, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def try_lock(directory: Path) -> None:
    """Take and drop the directory lock; ``BlockingIOError`` if it is held."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(descriptor)


def test_milestone_status_members():
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert MilestoneStatus.TIMEOUT == "timeout"
    assert "PHASE3_PENDING" not in MilestoneStatus.__members__


class TestDiscoverMilestones:
    def test_whole_name_match_rejects_decoys(self, tmp_path):
        for name in (
            "MILESTONE_3.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
            "MILESTONE_4.md\n",
        ):
            (tmp_path / name).write_text("x")

        assert foreman.discover_milestones(tmp_path) == [
            (3, tmp_path / "MILESTONE_3.md")
        ]

    def test_sorted_by_number(self, harness):
        harness.add_milestones(10, 2, 1)

        found = foreman.discover_milestones(harness.milestones)

        assert [number for number, _ in found] == [1, 2, 10]

    def test_cursor_filters_only_when_a_project_is_given(self, harness):
        harness.add_milestones(1, 2, 3)
        harness.seed_state({"last_processed_milestone": 2})

        filtered = foreman.discover_milestones(
            harness.milestones, project_path=harness.project
        )

        assert filtered == [(3, harness.milestones / "MILESTONE_3.md")]
        assert len(foreman.discover_milestones(harness.milestones)) == 3
        assert (harness.milestones / "MILESTONE_1.md").exists()

    def test_no_state_file_returns_all(self, harness):
        harness.add_milestones(1, 2)

        found = foreman.discover_milestones(harness.milestones, harness.project)

        assert [number for number, _ in found] == [1, 2]

    def test_string_cursor_is_ignored(self, harness):
        harness.add_milestones(1, 2)
        harness.seed_state({"last_processed_milestone": "2"})

        found = foreman.discover_milestones(harness.milestones, harness.project)

        assert [number for number, _ in found] == [1, 2]


@pytest.mark.parametrize(
    ("phase1_model", "model_map", "expected"),
    [
        ("p", {5: "five", "default": "d"}, "five"),
        ("p", {6: "six", "default": "d"}, "d"),
        ("p", {6: "six"}, "p"),
        ("p", None, "p"),
        (None, None, "m"),
        (None, {5: None, "default": None}, "m"),
        ("p", {5: None, "default": "d"}, "d"),
        (None, {"5": "string-key"}, "m"),
    ],
)
def test_resolve_phase1_model(phase1_model, model_map, expected):
    assert foreman.resolve_phase1_model(5, phase1_model, model_map, "m") == expected


def test_resolve_phase1_effort():
    assert foreman.resolve_phase1_effort("high", "low") == "high"
    assert foreman.resolve_phase1_effort(None, "low") == "low"
    assert foreman.resolve_phase1_effort(None, None) is None


class TestResolveProjectRoot:
    def test_env_wins_from_another_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "/somewhere/else")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/somewhere/else")

    def test_app_tier(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_tier(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)

        assert foreman._resolve_project_root() == tmp_path.resolve()

    def test_empty_env_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/app")

    @pytest.mark.parametrize(("present", "expected"), [("/app", True), ("/other", False)])
    def test_app_root_exists_asks_about_app(self, monkeypatch, present, expected):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "exists", lambda self: str(self) == present)
            result = foreman._app_root_exists()

        assert result is expected


class TestStateFileWrites:
    def test_a_failed_replace_leaves_the_previous_state_intact(
        self, tmp_path, monkeypatch
    ):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})

        def fail(source, target):
            raise OSError("disk")

        with monkeypatch.context() as patch:
            patch.setattr(foreman.os, "replace", fail)
            with pytest.raises(OSError):
                foreman._write_state(tmp_path, {"last_processed_milestone": 2})
            assert foreman._read_state(tmp_path) == {"last_processed_milestone": 1}

        foreman._write_state(tmp_path, {"last_processed_milestone": 2})

        assert foreman._read_state(tmp_path) == {"last_processed_milestone": 2}
        assert os.listdir(tmp_path / ".ai") == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {
                "last_processed_milestone": True,
                "operator_review": {"milestone": True, "summary": "s"},
            },
        )

        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

        entry = {"milestone": 1, "summary": "s"}
        foreman._write_state(
            tmp_path, {"last_processed_milestone": 1, "operator_review": entry}
        )

        assert foreman._read_cursor(tmp_path) == 1
        assert foreman._read_operator_review(tmp_path) == entry

    def test_invalid_json_propagates(self, harness):
        harness.state_path.write_text("{not json")

        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(harness.project)
        with pytest.raises(json.JSONDecodeError):
            foreman._read_cursor(harness.project)

    def test_missing_and_non_object_states_are_empty(self, harness):
        assert foreman._read_state(harness.project) == {}

        harness.state_path.write_text("[1, 2]")

        assert foreman._read_state(harness.project) == {}

    def test_non_dict_review_is_malformed(self, harness):
        harness.seed_state({"operator_review": "nope"})

        assert foreman._read_operator_review(harness.project) is None


class TestRunForemanValidationAndPaths:
    @pytest.mark.parametrize("as_file", [False, True])
    async def test_missing_project_directory(self, tmp_path, monkeypatch, as_file):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        project = tmp_path / "data" / PROJECT
        if as_file:
            project.parent.mkdir()
            project.write_text("x")

        with pytest.raises(FileNotFoundError) as caught:
            await foreman.run_foreman(THREAD, PROJECT)

        assert str(caught.value) == f"project directory not found: {project}"

    @pytest.mark.parametrize("as_file", [False, True])
    async def test_missing_milestones_directory(self, tmp_path, monkeypatch, as_file):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        milestones = tmp_path / "data" / PROJECT / ".ai" / "milestones"
        milestones.parent.mkdir(parents=True)
        if as_file:
            milestones.write_text("x")

        with pytest.raises(FileNotFoundError) as caught:
            await foreman.run_foreman(THREAD, PROJECT)

        assert str(caught.value) == f"milestones directory not found: {milestones}"

    async def test_database_sits_at_framework_root(self, harness):
        harness.add_milestones(1)

        assert await harness.run() == 0

        (repo,) = harness.repos
        expected = (harness.root / "data" / "threads.db").absolute()
        assert repo.given_db_path == str(expected)
        assert repo.closed

    async def test_database_path_is_absolute(self, harness, monkeypatch):
        monkeypatch.chdir(harness.root)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", ".")
        harness.add_milestones(1)

        await harness.run()

        assert harness.repos[0].given_db_path == str(
            Path.cwd() / "data" / "threads.db"
        )

    async def test_repo_closed_when_milestone_raises(self, harness):
        harness.add_milestones(1)

        def boom(number):
            raise RuntimeError("boom")

        harness.on_milestone = boom

        with pytest.raises(RuntimeError):
            await harness.run()

        assert harness.repos[0].closed
        try_lock(harness.project)

    async def test_start_and_end_payloads_are_flat(self, harness):
        harness.add_milestones(7)

        await harness.run(phase1_model="p1", effort="low", phase1_effort="high")

        start, end = harness.events()
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        for event in (start, end):
            assert event["milestone_index"] == 7
            assert event["milestone_name"] == "MILESTONE_7"
            assert "milestone_number" not in event
        assert start["container"] == "demo-delta-1"
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == "p1"
        assert start["effort"] == "low"
        assert start["phase1_effort"] == "high"
        assert end["status"] == "complete"
        assert isinstance(end["duration_seconds"], float)
        assert {"phase", "returncode", "reason"}.isdisjoint(end)

    async def test_detail_reaches_the_end_event(self, harness, monkeypatch):
        harness.add_milestones(1)

        async def fail(*args, **kwargs):
            args[10].update({"phase": 2, "returncode": None, "timed_out": True})
            return MilestoneStatus.TIMEOUT

        monkeypatch.setattr(foreman, "_run_milestone", fail)

        await harness.run()

        end = harness.events()[-1]
        assert end["status"] == "timeout"
        assert end["phase"] == 2
        assert end["returncode"] is None
        assert end["timed_out"] is True

    async def test_duration_is_per_milestone(self, harness, monkeypatch):
        harness.add_milestones(1, 2)
        clock = [100.0]
        monkeypatch.setattr(
            foreman, "time", SimpleNamespace(monotonic=lambda: clock[0])
        )

        def advance(number):
            clock[0] += {1: 5.0, 2: 7.0}[number]

        harness.on_milestone = advance

        await harness.run()

        ends = [e for e in harness.events() if e["event_type"] == "MILESTONE_END"]
        assert [e["duration_seconds"] for e in ends] == [5.0, 7.0]

    async def test_seam_arguments(self, harness):
        harness.add_milestones(1)
        model_map = {"default": "d"}

        await harness.run(
            model="m", timeout=9, phase1_model="p", phase1_model_map=model_map
        )

        ((args, kwargs),) = harness.calls
        assert args == (
            1,
            harness.milestones / "MILESTONE_1.md",
            THREAD,
            harness.project,
            "m",
            "p",
            model_map,
            "demo-delta-1",
            9,
            foreman.logger,
            {},
        )
        assert kwargs == {"effort": None, "phase1_effort": None}
        assert harness.amends == [(harness.project, foreman.logger)]

    async def test_model_and_effort_are_resolved_once(self, harness, monkeypatch):
        harness.add_milestones(1, 2)
        resolved = []

        def model():
            resolved.append("model")
            return "cfg-model"

        def effort():
            resolved.append("effort")
            return "medium"

        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", model)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", effort)

        await harness.run()

        assert sorted(resolved) == ["effort", "model"]
        assert [args[4] for args, _ in harness.calls] == ["cfg-model"] * 2
        assert [kwargs["effort"] for _, kwargs in harness.calls] == ["medium"] * 2

    async def test_no_session_log_file(self, harness):
        harness.add_milestones(1)

        await harness.run()

        assert not (harness.project / ".ai" / "foreman_session.log").exists()


async def test_empty_milestone_list_signal(harness, capsys):
    harness.add_milestones(1)
    harness.seed_state({"last_processed_milestone": 1})

    assert await harness.run() == 0

    captured = capsys.readouterr()
    assert captured.out == EMPTY_SIGNAL
    assert captured.err == ""
    assert harness.calls == []
    assert harness.repos[0].closed


class TestCanonicalUuid:
    async def test_event_log_uses_canonical_name(self, harness):
        harness.add_milestones(1)
        assert THREAD.upper() != THREAD

        await harness.run(thread=THREAD.upper())

        assert os.listdir(harness.project / ".claude") == [f"{THREAD}.jsonl"]
        assert [e["thread_id"] for e in harness.events()] == [THREAD, THREAD]

    async def test_seeded_row_is_read(self, harness, monkeypatch, caplog):
        harness.add_milestones(1)
        assert THREAD.upper() != THREAD
        repo = MemoryRepository("unused")
        await REAL_REPOSITORY.create(repo, uuid=THREAD)
        monkeypatch.setattr(
            foreman.persistence, "ThreadRepository", lambda db_path: repo
        )

        assert await harness.run(thread=THREAD.upper()) == 0

        assert repo.created == []
        assert repo.statuses == ["complete"]
        assert records_at(caplog, logging.WARNING) == []

    async def test_seam_receives_canonical_uuid(self, harness):
        harness.add_milestones(1)
        assert THREAD.upper() != THREAD

        await harness.run(thread=THREAD.upper())

        assert harness.calls[0][0][2] == THREAD


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize("status", FAILING)
    async def test_failure_stops_the_run(self, harness, status):
        harness.add_milestones(1, 2)
        harness.outcomes = {1: status}

        assert await harness.run() == 1

        assert harness.ran() == [1]
        assert not harness.state_path.exists()
        assert harness.repos[0].statuses == [status.value]
        assert harness.amends == []


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, harness, caplog):
        harness.add_milestones(1, 2, 3)
        harness.seed_state({"last_processed_milestone": 1})
        before = harness.state_path.read_bytes()
        harness.outcomes = {2: MilestoneStatus.PAUSED_USAGE_LIMIT}

        assert await harness.run() == 2

        assert harness.ran() == [2]
        assert harness.state_path.read_bytes() == before
        assert harness.repos[0].statuses == ["paused_usage_limit"]
        assert harness.amends == []
        assert records_at(caplog, logging.ERROR) == []


class TestRunForemanSuccessPath:
    async def test_all_milestones_run_in_order(self, harness):
        harness.add_milestones(2, 10, 1)

        assert await harness.run() == 0

        assert harness.ran() == [1, 2, 10]
        assert harness.state() == {"last_processed_milestone": 10}
        assert len(harness.amends) == 3

    async def test_only_the_terminal_status_is_persisted(self, harness, caplog):
        harness.add_milestones(1)

        await harness.run()

        assert harness.repos[0].statuses == ["complete"]
        assert records_at(caplog, logging.WARNING) == [
            SEED_WARNING.format(
                thread=THREAD, db_path=harness.root / "data" / "threads.db"
            )
        ]
        assert harness.repos[0].created == [THREAD]

    @pytest.mark.parametrize(("given", "received"), [("", ""), (None, "demo-delta-1")])
    async def test_only_a_missing_container_is_defaulted(
        self, harness, given, received
    ):
        harness.add_milestones(1)

        await harness.run(container_name=given)

        assert harness.calls[0][0][7] == received

    async def test_cursor_written_before_amend(self, harness):
        harness.add_milestones(1, 2)
        seen = []
        harness.on_amend = lambda: seen.append(
            harness.state()["last_processed_milestone"]
        )

        await harness.run()

        assert seen == [1, 2]

    async def test_end_event_precedes_amend(self, harness):
        harness.add_milestones(1, 2)
        seen = []
        harness.on_amend = lambda: seen.append(
            (harness.events()[-1]["event_type"], harness.events()[-1]["milestone_index"])
        )

        await harness.run()

        assert seen == [("MILESTONE_END", 1), ("MILESTONE_END", 2)]

    async def test_state_file_preserves_unrelated_keys(self, harness):
        harness.add_milestones(1, 2, 3)
        harness.seed_state({"custom_key": "preserved", "phase3_pending": 1})

        assert await harness.run() == 0

        assert harness.state() == {
            "custom_key": "preserved",
            "phase3_pending": 1,
            "last_processed_milestone": 3,
        }


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, harness, caplog):
        harness.add_milestones(1, 2)
        harness.amend_result = 7

        assert await harness.run() == 0

        assert harness.ran() == [1, 2]
        assert (
            "commit amendment for milestone 2 exited 7 \N{EM DASH} continuing"
            in records_at(caplog, logging.WARNING)
        )

    async def test_exception_warns_and_continues(self, harness, caplog):
        harness.add_milestones(1, 2)
        harness.amend_result = RuntimeError("no git")

        assert await harness.run() == 0

        assert harness.ran() == [1, 2]
        assert (
            "commit amendment for milestone 2 raised RuntimeError('no git') "
            "\N{EM DASH} continuing" in records_at(caplog, logging.WARNING)
        )


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, harness, caplog):
        harness.add_milestones(1, 2)
        harness.reviews = {1: "check the seam"}

        assert await harness.run() == 2

        assert harness.ran() == [1]
        assert len(harness.amends) == 1
        assert harness.state() == {
            "last_processed_milestone": 1,
            "operator_review": {"milestone": 1, "summary": "check the seam"},
        }
        assert harness.repos[0].statuses[-1] == "complete"
        assert records_at(caplog, logging.ERROR) == [pause_banner(1, "check the seam")]

    async def test_review_on_the_only_milestone_pauses(self, harness):
        harness.add_milestones(1)
        harness.reviews = {1: "s"}

        assert await harness.run() == 2

        assert harness.state()["operator_review"] == {"milestone": 1, "summary": "s"}

    async def test_writing_a_review_keeps_other_keys(self, harness):
        harness.add_milestones(1)
        harness.seed_state({"custom_key": "kept"})
        harness.reviews = {1: "s"}

        await harness.run()

        assert harness.state() == {
            "custom_key": "kept",
            "last_processed_milestone": 1,
            "operator_review": {"milestone": 1, "summary": "s"},
        }

    async def test_unacknowledged_review_is_not_cleared(self, harness):
        harness.add_milestones(1)
        harness.seed_state({"operator_review": {"milestone": 1, "summary": "s"}})
        before = harness.state_path.read_bytes()
        harness.outcomes = {1: MilestoneStatus.PHASE1_FAILED}

        assert await harness.run() == 1

        assert harness.state_path.read_bytes() == before

    async def test_review_beyond_the_cursor_is_kept(self, harness):
        harness.add_milestones(1, 2)
        harness.seed_state(
            {
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 3, "summary": "s"},
            }
        )
        before = harness.state_path.read_bytes()
        harness.outcomes = {2: MilestoneStatus.PHASE1_FAILED}

        assert await harness.run() == 1

        assert harness.state_path.read_bytes() == before

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, harness, capsys, caplog
    ):
        harness.add_milestones(1)
        harness.seed_state(
            {
                "custom_key": "kept",
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 1, "summary": "s"},
            }
        )

        assert await harness.run() == 0

        assert capsys.readouterr().out == EMPTY_SIGNAL
        assert harness.state() == {
            "custom_key": "kept",
            "last_processed_milestone": 1,
        }
        assert records_at(caplog, logging.INFO) == [
            "Resuming past operator review requested at milestone 1"
        ]

    async def test_entry_without_summary_is_cleared(self, harness):
        harness.add_milestones(3)
        harness.seed_state(
            {"last_processed_milestone": 3, "operator_review": {"milestone": 3}}
        )

        await harness.run()

        assert harness.state() == {"last_processed_milestone": 3}


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(self, harness, caplog):
        harness.add_milestones(1, 2)
        harness.reviews = {1: "s"}
        assert await harness.run() == 2
        caplog.clear()

        assert await harness.run() == 0

        assert harness.ran() == [1, 2]
        assert harness.state() == {"last_processed_milestone": 2}
        assert (
            "Resuming past operator review requested at milestone 1"
            in records_at(caplog, logging.INFO)
        )


class TestOneForemanPerBuild:
    async def test_held_lock_refuses_the_run(self, harness, caplog):
        harness.add_milestones(1)
        descriptor = os.open(harness.project, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = await harness.run()
        finally:
            os.close(descriptor)

        assert result == 1
        assert records_at(caplog, logging.ERROR) == [
            "a Foreman is already running demo"
        ]
        assert harness.calls == []
        assert harness.amends == []
        assert harness.repos == []
        assert not (harness.project / ".claude").exists()
        assert not harness.state_path.exists()

    async def test_lock_is_held_for_the_run(self, harness):
        harness.add_milestones(1)
        refused = []

        def probe(number):
            with pytest.raises(BlockingIOError):
                try_lock(harness.project)
            refused.append(number)

        harness.on_milestone = probe

        assert await harness.run() == 0

        assert refused == [1]
        try_lock(harness.project)

    async def test_lock_released_when_close_raises(self, harness, monkeypatch):
        harness.add_milestones(1)

        class FailingClose(MemoryRepository):
            async def close(self) -> None:
                await super().close()
                raise RuntimeError("close failed")

        monkeypatch.setattr(foreman.persistence, "ThreadRepository", FailingClose)

        with pytest.raises(RuntimeError, match="close failed"):
            await harness.run()

        try_lock(harness.project)

    def test_killed_holder_does_not_refuse(self, harness):
        harness.add_milestones(1)
        code = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('locked', flush=True)\n"
            "time.sleep(15)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", code, str(harness.project)],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout.readline() == "locked\n"
            with pytest.raises(BlockingIOError):
                try_lock(harness.project)
        finally:
            holder.kill()
            holder.communicate(timeout=10)

        assert asyncio.run(harness.run()) == 0
        assert harness.ran() == [1]


class TestLazyExports:
    def test_new_exports_are_absolute_and_resolve(self):
        for name in ("run_foreman", "discover_milestones"):
            assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.foreman"
            assert getattr(orchestrator, name) is getattr(foreman, name)

    def test_no_prior_key_removed(self):
        prior = {
            "init_project",
            "start_target_runtime",
            "BlueprintValidationError",
            "BootstrapError",
            "log_event",
            "MILESTONE_START",
            "MILESTONE_END",
        }

        assert prior <= set(orchestrator._LAZY_IMPORTS)


# The milestone body, called directly, with the CLI and git faked.

BODY_LOGGER = "test.milestone_body"
SUBJECT = "feat: MILESTONE_3 - Example Title"
GREEN = (0, "ok", "")
LIMIT = (1, "usage limit reached", "")
PAUSE_LINE = "OPERATOR REVIEW REQUESTED: look here"
FAILED_CHECK = [
    "PHASE 2 COMPLETION CHECK: FAILED",
    "  expected HEAD subject prefix: feat: MILESTONE_3",
    "  actual HEAD subject: chore: other",
    "Cursor not advanced.",
]


class Body:
    """Every seam below ``_run_milestone`` faked, over a temporary project."""

    def __init__(self, root: Path, monkeypatch, caplog) -> None:
        self.caplog = caplog
        self.project = root / "data" / PROJECT
        milestones = self.project / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        self.spec = milestones / "MILESTONE_3.md"
        self.spec.write_text("### Milestone 3: Example Title\n")
        self.logger = logging.getLogger(BODY_LOGGER)
        self.detail: dict = {}
        self.cli = AsyncMock(side_effect=[GREEN, GREEN])
        self.intent = AsyncMock(return_value=0)
        self.commit = AsyncMock(return_value=(0, SUBJECT))
        self.verify = AsyncMock(return_value=(True, SUBJECT))
        self.order = Mock()
        for name in ("cli", "intent", "commit", "verify"):
            self.order.attach_mock(getattr(self, name), name)
        recovery = foreman.config_loader.RecoveryConfig(
            api_retry_max=0,
            api_retry_base_delay_seconds=0,
            usage_limit_wait_cap_minutes=0,
        )
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config", lambda: recovery
        )
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self.cli)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self.intent)
        monkeypatch.setattr(foreman, "_run_git_commit", self.commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self.verify)

    async def run(
        self,
        number: int = 3,
        *,
        model="run-model",
        phase1_model=None,
        phase1_model_map=None,
        timeout=None,
        **efforts,
    ) -> MilestoneStatus:
        return await foreman._run_milestone(
            number,
            self.spec,
            THREAD,
            self.project,
            model,
            phase1_model,
            phase1_model_map,
            "demo-delta-1",
            timeout,
            self.logger,
            self.detail,
            **efforts,
        )

    def lines(self, level: int) -> list[str]:
        return [
            r.getMessage()
            for r in self.caplog.records
            if r.name == BODY_LOGGER and r.levelno == level
        ]

    def sent(self, key: str) -> list:
        return [call.kwargs[key] for call in self.cli.call_args_list]

    def steps(self) -> list[str]:
        return [call[0] for call in self.order.mock_calls]


@pytest.fixture
def body(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    return Body(tmp_path, monkeypatch, caplog)


def fake_clock(monkeypatch, body: Body, *outcomes) -> None:
    """Make each CLI call take five seconds on the Foreman's clock."""
    clock = [100.0]
    pending = list(outcomes)

    async def call(**kwargs):
        clock[0] += 5.0
        outcome = pending.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    body.cli.side_effect = call
    monkeypatch.setattr(foreman, "time", SimpleNamespace(monotonic=lambda: clock[0]))


def snapshot(root: Path) -> dict:
    return {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


class TestExtractOperatorReview:
    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            ("  OPERATOR REVIEW REQUESTED: foo", "foo"),
            ("**OPERATOR REVIEW REQUESTED:**", None),
            ("`OPERATOR REVIEW REQUESTED: foo`", None),
            ("see OPERATOR REVIEW REQUESTED: foo", None),
            (
                "OPERATOR REVIEW REQUESTED: one\nx\nOPERATOR REVIEW REQUESTED: two\ny",
                "two",
            ),
            ("OPERATOR REVIEW REQUESTED:   " + "a" * 300 + "b" * 100, "a" * 300),
            ("OPERATOR REVIEW REQUESTED:", "(no summary given)"),
            ("OPERATOR REVIEW REQUESTED:   \n", "(no summary given)"),
            ("all good", None),
            ("", None),
        ],
    )
    def test_extract_operator_review_cases(self, stdout, expected):
        assert foreman._extract_operator_review(stdout) == expected


class TestRunMilestoneFlow:
    async def test_phase1_pause_detail_attribution(self, body):
        body.cli.side_effect = [LIMIT]

        assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        assert body.detail == {
            "phase": 1,
            "returncode": 1,
            "reason": "usage_limit_pause",
        }
        assert body.cli.await_count == 1
        body.commit.assert_not_awaited()


async def test_phase2_pause_detail_attribution(body):
    body.cli.side_effect = [GREEN, LIMIT]

    assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

    assert body.detail == {"phase": 2, "returncode": 1, "reason": "usage_limit_pause"}
    body.commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("efforts", "sent", "shown"),
    [
        ({"effort": "high", "phase1_effort": "medium"}, ["medium", "high"], "medium"),
        ({"effort": "low"}, ["low", "low"], "low"),
        ({}, [None, None], "default"),
    ],
)
async def test_effort_parameter_threading(body, efforts, sent, shown):
    await body.run(**efforts)

    assert body.sent("effort") == sent
    assert body.lines(logging.INFO)[0] == (
        f"MILESTONE 3 Phase 1 model=run-model effort={shown}"
    )


async def test_dispatch_line_is_logged_before_the_phase1_call(body):
    body.cli.side_effect = asyncio.TimeoutError

    await body.run()

    assert (
        "MILESTONE 3 Phase 1 model=run-model effort=default"
        in body.lines(logging.INFO)
    )


@pytest.mark.parametrize(
    ("overrides", "sent"),
    [
        ({"phase1_model_map": {2: "sonnet"}}, ["sonnet", "run-model"]),
        ({"phase1_model": "haiku"}, ["haiku", "run-model"]),
        ({}, ["run-model", "run-model"]),
    ],
)
async def test_phase1_model_resolution_in_milestone(body, overrides, sent):
    await body.run(2, **overrides)

    assert body.sent("model") == sent
    assert (
        f"MILESTONE 2 Phase 1 model={sent[0]} effort=default"
        in body.lines(logging.INFO)
    )


async def test_no_phase3_executed(body):
    assert await body.run() == MilestoneStatus.COMPLETE

    assert body.cli.await_count == 2
    assert not [key for key in body.detail if key.startswith("phase_3_")]


async def test_phase1_sentinel_is_ignored(body):
    body.cli.side_effect = [(0, PAUSE_LINE, ""), GREEN]

    assert await body.run() == MilestoneStatus.COMPLETE

    assert "operator_review" not in body.detail
    assert body.lines(logging.WARNING) == []


async def test_operator_review_is_extracted_and_the_commit_still_runs(body):
    body.cli.side_effect = [GREEN, (0, PAUSE_LINE, "")]

    assert await body.run() == MilestoneStatus.COMPLETE

    assert body.detail == {"operator_review": "look here"}
    assert body.lines(logging.WARNING) == [
        "MILESTONE 3 Phase 2 requested operator review: look here"
    ]
    body.commit.assert_awaited_once()
    body.verify.assert_awaited_once()


async def test_operator_review_survives_a_failed_commit(body):
    body.cli.side_effect = [GREEN, (0, PAUSE_LINE, "")]
    body.commit.return_value = (1, SUBJECT)

    assert await body.run() == MilestoneStatus.PHASE2_FAILED

    assert body.detail["reason"] == "commit_failed"
    assert body.detail["operator_review"] == "look here"


async def test_green_milestone_writes_nothing_in_the_project(body):
    before = snapshot(body.project)

    assert await body.run() == MilestoneStatus.COMPLETE

    assert snapshot(body.project) == before
    assert not (body.project / ".ai" / "foreman_session.log").exists()


async def test_result_line_tails_are_bounded(body):
    noisy = "x" * 400 + "y" * 500
    body.cli.side_effect = [(3, noisy, noisy)]

    await body.run()

    (line,) = [x for x in body.lines(logging.INFO) if "exit_code=" in x]
    assert line.endswith(f" stdout_tail={'y' * 500!r} stderr_tail={'y' * 500!r}")


async def test_failed_line_tail_is_bounded(body):
    body.cli.side_effect = [(3, "", "x" * 400 + "y" * 500)]

    await body.run()

    assert body.lines(logging.ERROR) == [
        f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}"
    ]


async def test_phase_exit_code_and_duration_lines(body):
    await body.run()

    for phase in (1, 2):
        pattern = (
            rf"MILESTONE 3 Phase {phase} exit_code=0 duration=\d+\.\ds "
            r"stdout_tail='ok' stderr_tail=''"
        )
        matched = [
            x for x in body.lines(logging.INFO) if re.fullmatch(pattern, x)
        ]
        assert len(matched) == 1


@pytest.mark.parametrize("phase", [1, 2])
async def test_timeout_line_records_the_limit(body, monkeypatch, phase):
    fake_clock(monkeypatch, body, *[GREEN] * (phase - 1), asyncio.TimeoutError())

    assert await body.run(timeout=9) == MilestoneStatus.TIMEOUT

    assert body.detail == {"phase": phase, "returncode": None, "timed_out": True}
    assert body.lines(logging.ERROR) == [
        f"MILESTONE 3 Phase {phase} TIMEOUT after 5.0s (limit=9s)"
    ]
    assert not [
        r
        for r in body.caplog.records
        if f"Phase {phase} exit_code=" in r.getMessage()
    ]
    body.commit.assert_not_awaited()


async def test_phase2_timeout_payload(body):
    body.cli.side_effect = [GREEN, asyncio.TimeoutError()]

    assert await body.run() == MilestoneStatus.TIMEOUT

    assert body.detail == {"phase": 2, "returncode": None, "timed_out": True}


@pytest.mark.parametrize("phase", [1, 2])
async def test_failing_exit_still_logs_its_result_line(body, phase):
    body.cli.side_effect = [*[GREEN] * (phase - 1), (3, "out", "boom")]

    await body.run()

    (line,) = [x for x in body.lines(logging.INFO) if "exit_code=3" in x]
    assert line.startswith(f"MILESTONE 3 Phase {phase} exit_code=3 ")
    assert line.endswith(" stdout_tail='out' stderr_tail='boom'")


@pytest.mark.parametrize("phase", [1, 2])
async def test_usage_pause_still_logs_its_result_line(body, phase):
    body.cli.side_effect = [*[GREEN] * (phase - 1), LIMIT]

    assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

    (line,) = [x for x in body.lines(logging.INFO) if "exit_code=1" in x]
    assert line.startswith(f"MILESTONE 3 Phase {phase} exit_code=1 ")
    assert "stdout_tail='usage limit reached'" in line


@pytest.mark.parametrize("phase", [1, 2])
async def test_each_phase_names_itself_to_recovery(body, phase):
    body.cli.side_effect = [*[GREEN] * (phase - 1), LIMIT]

    await body.run(7)

    (banner,) = [x for x in records_at(body.caplog, logging.ERROR) if "PAUSED" in x]
    assert f"milestone 7 Phase {phase} " in banner


async def test_every_phase_pins_project_path_as_cwd(body):
    await body.run()

    assert len(body.cli.call_args_list) == 2
    for call in body.cli.call_args_list:
        assert call.kwargs["project_path"] == str(body.project)
        assert isinstance(call.kwargs["project_path"], str)


async def test_both_phases_receive_the_target_persona_path(body):
    await body.run()

    expected = str(
        Path(body.project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
    )
    assert body.sent("persona_file") == [expected, expected]


async def test_timeout_is_forwarded_to_both_phases(body):
    await body.run(timeout=17)

    assert body.sent("timeout") == [17, 17]


async def test_phase1_failure(body):
    body.cli.side_effect = [(3, "", "boom")]

    assert await body.run() == MilestoneStatus.PHASE1_FAILED

    assert body.detail == {"phase": 1, "returncode": 3}
    assert body.cli.await_count == 1
    body.commit.assert_not_awaited()
    assert body.lines(logging.ERROR) == [
        "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'"
    ]


async def test_phase2_failure(body):
    body.cli.side_effect = [GREEN, (5, "", "bad")]

    assert await body.run() == MilestoneStatus.PHASE2_FAILED

    assert body.detail == {"phase": 2, "returncode": 5}
    body.commit.assert_not_awaited()
    assert body.lines(logging.ERROR) == [
        "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'"
    ]


async def test_clean_run_commits_and_completes(body):
    assert await body.run() == MilestoneStatus.COMPLETE

    assert body.detail == {}
    body.commit.assert_awaited_once_with(body.project, 3, body.spec, body.logger)
    body.verify.assert_awaited_once_with(body.project, 3)
    assert body.steps() == ["cli", "intent", "cli", "commit", "verify"]
    assert f"MILESTONE 3 committed: {SUBJECT}" in body.lines(logging.INFO)
    assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {SUBJECT})" in body.lines(
        logging.INFO
    )
    assert records_at(body.caplog, logging.WARNING) == []
    assert {r.name for r in body.caplog.records} == {BODY_LOGGER}


async def test_git_commit_failure_ends_milestone(body):
    body.commit.return_value = (1, SUBJECT)

    assert await body.run() == MilestoneStatus.PHASE2_FAILED

    assert body.detail == {
        "reason": "commit_failed",
        "phase": 2,
        "returncode": 1,
        "expected_subject": SUBJECT,
    }
    body.verify.assert_not_awaited()
    assert body.lines(logging.ERROR) == [
        f"MILESTONE 3 commit FAILED with exit code 1 (subject '{SUBJECT}'). "
        "Cursor not advanced."
    ]


async def test_written_subject_absent_on_complete(body):
    assert await body.run() == MilestoneStatus.COMPLETE

    assert "written_subject" not in body.detail


async def test_canonical_commit_gate_failure_detail(body):
    body.cli.side_effect = [GREEN, (0, PAUSE_LINE, "")]
    body.verify.return_value = (False, "chore: other")

    assert await body.run() == MilestoneStatus.PHASE2_FAILED

    assert body.detail.pop("operator_review") == "look here"
    assert body.detail == {
        "phase": 2,
        "returncode": -1,
        "reason": "missing_canonical_commit",
        "written_subject": SUBJECT,
        "expected_prefix": "feat: MILESTONE_3",
        "head_subject": "chore: other",
    }
    (failure,) = body.lines(logging.ERROR)
    assert failure.splitlines() == FAILED_CHECK


async def test_phase2_prompt_carries_phase1_stdout(body):
    body.cli.side_effect = [(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), GREEN]

    await body.run()

    prompt = body.sent("prompt")[1]
    assert "PHASE1-STDOUT-MARK" in prompt
    assert "PHASE1-STDERR-MARK" not in prompt


async def test_phase2_prompt_carries_phase1_duration(body, monkeypatch):
    async def slow(**kwargs):
        await asyncio.sleep(0.2)
        return GREEN

    body.cli.side_effect = slow
    monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)

    await body.run()

    prompt = body.sent("prompt")[1]
    assert "NOTE: Phase 1 took" in prompt
    assert "Phase 1 completed in 0.0s" not in prompt


class TestIntentToAddStep:
    async def test_runs_once_between_the_phases(self, body):
        await body.run()

        body.intent.assert_awaited_once_with(body.project, body.logger)
        assert body.steps()[:3] == ["cli", "intent", "cli"]

    @pytest.mark.parametrize(
        "outcome", [(3, "", "boom"), asyncio.TimeoutError(), LIMIT]
    )
    async def test_skipped_when_phase1_does_not_succeed(self, body, outcome):
        body.cli.side_effect = [outcome]

        await body.run()

        body.intent.assert_not_awaited()

    async def test_an_error_is_logged_and_the_milestone_goes_on(self, body):
        body.intent.side_effect = RuntimeError("x")

        assert await body.run() == MilestoneStatus.COMPLETE

        assert body.cli.await_count == 2
        body.commit.assert_awaited_once()
        assert records_at(body.caplog, logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') "
            "\N{EM DASH} continuing"
        ]
        assert body.lines(logging.WARNING) == records_at(body.caplog, logging.WARNING)

    async def test_cancellation_propagates(self, body):
        body.intent.side_effect = asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await body.run()

        assert body.cli.await_count == 1


# The loop and the real milestone body together, and the signature detectors.

POSITIONAL = inspect.Parameter.POSITIONAL_OR_KEYWORD
KEYWORD = inspect.Parameter.KEYWORD_ONLY


def test_invoke_with_recovery_signature():
    params = inspect.signature(foreman._invoke_with_recovery).parameters

    assert list(params) == [
        "prompt",
        "project_path",
        "milestone_number",
        "phase",
        "model",
        "timeout",
        "recovery",
        "effort",
    ]
    assert [p.kind for p in params.values()] == [POSITIONAL, *[KEYWORD] * 7]
    assert params["effort"].default is None
    assert "logger" not in params


def test_run_git_amend_signature():
    signature = inspect.signature(foreman._run_git_amend)

    assert list(signature.parameters) == ["project_path", "logger"]
    assert [p.kind for p in signature.parameters.values()] == [POSITIONAL] * 2
    assert signature.return_annotation is int


def test_logger_is_named_for_the_module():
    # caplog captures records, so it cannot tell a hand-picked logger name.
    assert foreman.logger.name == foreman.__name__


def test_run_milestone_signature():
    params = inspect.signature(foreman._run_milestone).parameters

    assert list(params) == [
        "milestone_number",
        "milestone_path",
        "thread_id",
        "project_path",
        "model",
        "phase1_model",
        "phase1_model_map",
        "container_name",
        "timeout",
        "logger",
        "detail",
        "effort",
        "phase1_effort",
    ]
    assert [p.kind for p in params.values()] == [*[POSITIONAL] * 11, *[KEYWORD] * 2]
    assert params["effort"].default is None
    assert params["phase1_effort"].default is None


class RealLoop(Harness):
    """A project whose milestone body and repository are real; CLI and git faked."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root = root
        self.project = root / "data" / PROJECT
        self.milestones = self.project / ".ai" / "milestones"
        self.milestones.mkdir(parents=True)
        self.state_path = self.project / ".ai" / "foreman_state.json"
        self.db_path = root / "data" / "threads.db"
        self.cli = AsyncMock(return_value=GREEN)
        self.commit = AsyncMock(return_value=(0, SUBJECT))
        self.verify = AsyncMock(return_value=(True, SUBJECT))
        self.amend = AsyncMock(return_value=0)
        recovery = foreman.config_loader.RecoveryConfig(
            api_retry_max=0,
            api_retry_base_delay_seconds=0,
            usage_limit_wait_cap_minutes=0,
        )
        for target, name, fake in (
            (foreman, "_resolve_project_root", lambda: root),
            (foreman.config_loader, "get_default_claude_model", lambda: "cfg-model"),
            (foreman.config_loader, "get_default_claude_effort", lambda: None),
            (foreman.config_loader, "get_recovery_config", lambda: recovery),
            (foreman.tools, "invoke_claude_cli", self.cli),
            (foreman, "_run_git_commit", self.commit),
            (foreman, "_verify_canonical_commit", self.verify),
            (foreman, "_run_git_amend", self.amend),
            (foreman, "_run_git_intent_to_add", AsyncMock(return_value=0)),
        ):
            monkeypatch.setattr(target, name, fake)

    def sent(self, key: str) -> list:
        return [call.kwargs[key] for call in self.cli.call_args_list]

    async def row(self, thread: str = THREAD):
        """Read a thread row over a second, independent connection."""
        repo = persistence.ThreadRepository(db_path=str(self.db_path))
        try:
            return await repo.read(thread)
        finally:
            await repo.close()


@pytest.fixture
def real_loop(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    return RealLoop(tmp_path, monkeypatch)


def spy_on_milestone(monkeypatch) -> list[tuple[tuple, dict]]:
    """Record what ``_run_milestone`` receives, then run the real body."""
    calls: list[tuple[tuple, dict]] = []
    real = foreman._run_milestone

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return await real(*args, **kwargs)

    monkeypatch.setattr(foreman, "_run_milestone", spy)
    return calls


class TestReadMissPersistence:
    async def test_new_row_is_visible_to_a_second_connection(self, real_loop):
        real_loop.add_milestones(1)

        assert await real_loop.run() == 0

        assert await real_loop.row() is not None

    async def test_upper_case_uuid_is_seeded_once_under_the_canonical_form(
        self, real_loop, caplog
    ):
        real_loop.add_milestones(1)
        assert THREAD.upper() != THREAD
        seed_warning = SEED_WARNING.format(thread=THREAD, db_path=real_loop.db_path)

        assert await real_loop.run(thread=THREAD.upper()) == 0

        assert await real_loop.row(THREAD) is not None
        assert seed_warning in records_at(caplog, logging.WARNING)
        caplog.clear()

        assert await real_loop.run(thread=THREAD.upper()) == 0

        assert not [x for x in records_at(caplog, logging.WARNING) if "not found" in x]
        with contextlib.closing(sqlite3.connect(real_loop.db_path)) as connection:
            rows = connection.execute("SELECT uuid FROM threads").fetchall()
        assert rows == [(THREAD,)]


async def test_timeout_reaches_the_cli_from_run_foreman(real_loop):
    real_loop.add_milestones(1)
    assert foreman.config_loader.get_foreman_timeout() != 4321

    assert await real_loop.run(timeout=4321) == 0

    assert real_loop.sent("timeout") == [4321, 4321]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, real_loop):
        real_loop.add_milestones(1)

        assert await real_loop.run() == 0

        assert real_loop.sent("model") == ["cfg-model", "cfg-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, real_loop):
        real_loop.add_milestones(1, 2)
        real_loop.cli.side_effect = [GREEN, GREEN, (9, "", "err")]

        assert await real_loop.run() == 1

        end = real_loop.events()[-1]
        assert end["event_type"] == "MILESTONE_END"
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        assert (await real_loop.row()).status == "phase1_failed"


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, real_loop, monkeypatch):
        real_loop.add_milestones(1)
        calls = spy_on_milestone(monkeypatch)

        assert (
            await real_loop.run(
                timeout=99,
                phase1_model="p1",
                phase1_model_map={1: "mapped"},
                phase1_effort="low",
            )
            == 0
        )

        ((args, kwargs),) = calls
        assert args == (
            1,
            real_loop.milestones / "MILESTONE_1.md",
            THREAD,
            real_loop.project,
            "cfg-model",
            "p1",
            {1: "mapped"},
            f"{PROJECT}-delta-1",
            99,
            foreman.logger,
            {},
        )
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, real_loop, monkeypatch):
        real_loop.add_milestones(4)
        real_loop.cli.side_effect = [(0, "", ""), (7, "", "bad")]
        calls = spy_on_milestone(monkeypatch)

        result = await real_loop.run(
            container_name="box",
            model="run-model",
            phase1_model="p1-model",
            effort="high",
            phase1_effort="low",
        )

        assert result == 1
        assert len(calls) == 1
        start, end = real_loop.events()
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "box"
        assert start["model"] == "run-model"
        assert start["phase1_model"] == "p1-model"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)


async def test_effort_resolution_through_the_loop(real_loop, monkeypatch):
    real_loop.add_milestones(1)
    monkeypatch.setattr(
        foreman.config_loader, "get_default_claude_effort", lambda: "xhigh"
    )
    calls = spy_on_milestone(monkeypatch)

    assert await real_loop.run(phase1_effort="low") == 0

    start = real_loop.events()[0]
    assert (start["effort"], start["phase1_effort"]) == ("xhigh", "low")
    ((_, kwargs),) = calls
    assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}
    assert real_loop.sent("effort") == ["low", "xhigh"]


async def test_start_payload_carries_resolved_values(real_loop, monkeypatch):
    real_loop.add_milestones(1)
    monkeypatch.setattr(
        foreman.config_loader, "get_default_claude_effort", lambda: "xhigh"
    )

    assert await real_loop.run() == 0

    start = real_loop.events()[0]
    assert start["event_type"] == "MILESTONE_START"
    assert start["phase1_effort"] == "xhigh"
    assert start["model"] == "cfg-model"
    assert start["phase1_model"] == "cfg-model"


async def test_phase2_usage_pause_through_the_loop(real_loop):
    real_loop.add_milestones(1)
    real_loop.cli.side_effect = [GREEN, LIMIT]

    assert await real_loop.run() == 2

    end = real_loop.events()[-1]
    assert end["event_type"] == "MILESTONE_END"
    assert end["status"] == "paused_usage_limit"
    assert end["phase"] == 2
    assert end["reason"] == "usage_limit_pause"
    assert end["returncode"] != -1
    assert not real_loop.state_path.exists()
    real_loop.amend.assert_not_awaited()


async def test_green_milestone_through_the_loop(real_loop):
    real_loop.add_milestones(1)

    assert await real_loop.run() == 0

    assert real_loop.cli.await_count == 2
    end = real_loop.events()[-1]
    assert end["event_type"] == "MILESTONE_END"
    assert end["status"] == "complete"
    assert not [key for key in end if key.startswith("phase_3")]
    assert real_loop.state()["last_processed_milestone"] == 1


async def test_canonical_commit_gate_failure_through_the_loop(real_loop, caplog):
    real_loop.add_milestones(3)
    real_loop.cli.side_effect = [GREEN, (0, PAUSE_LINE, "")]
    real_loop.verify.return_value = (False, "chore: other")

    assert await real_loop.run() == 1

    assert not real_loop.state_path.exists()
    real_loop.amend.assert_not_awaited()
    end = real_loop.events()[-1]
    assert end["event_type"] == "MILESTONE_END"
    assert end["phase"] == 2
    assert end["returncode"] == -1
    assert end["reason"] == "missing_canonical_commit"
    assert end["expected_prefix"] == "feat: MILESTONE_3"
    assert end["head_subject"] == "chore: other"
    assert end["written_subject"] == SUBJECT
    assert end["operator_review"] == "look here"
    (failure,) = records_at(caplog, logging.ERROR)
    assert failure.splitlines() == FAILED_CHECK


async def test_amend_receives_the_module_logger(real_loop):
    real_loop.add_milestones(1)

    assert await real_loop.run() == 0

    real_loop.amend.assert_awaited_once()
    assert real_loop.amend.await_args.args[1] is foreman.logger
