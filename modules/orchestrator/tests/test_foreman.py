"""Tests for the Foreman engine: discovery, run state, the loop and one milestone.

The loop tests replace both execution seams with fakes and use a ``:memory:``
thread database. The milestone tests call ``_run_milestone`` directly, with the
CLI, git and prompt helpers faked. The integration tests run the loop with the
real ``_run_milestone``, with the CLI and git helpers faked.
"""
import asyncio
import inspect
import json
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.core.config_loader as config_loader
import app.core.persistence as persistence
import app.orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import MilestoneStatus

# Hex letters, so that the upper-case form differs from the canonical one.
THREAD_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROJECT = "demo"
EMPTY_LINE = "No unprocessed milestones found. Exiting.\n"
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}


class RecordingRepository(persistence.ThreadRepository):
    """A ``:memory:`` repository that records how the engine used it."""

    def __init__(self):
        super().__init__(db_path=":memory:")
        self.requested_db_path = None
        self.closed = False
        self.statuses = []
        self.rows_at_close = None

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self):
        if self._connection is not None:
            async with self._connection.execute(
                "SELECT uuid, status FROM threads"
            ) as cursor:
                self.rows_at_close = [tuple(row) for row in await cursor.fetchall()]
        await super().close()
        self.closed = True


class FakeSeams:
    """Stand-ins for ``_run_milestone`` and ``_run_git_amend``."""

    def __init__(self):
        self.results = {}
        self.details = {}
        self.milestone_calls = []
        self.amend_calls = []
        self.cursors_at_amend = []
        self.amend_result = 0

    @property
    def milestones_run(self):
        return [args[0] for args, _ in self.milestone_calls]

    async def run_milestone(self, *args, **kwargs):
        self.milestone_calls.append((args, kwargs))
        number, detail = args[0], args[10]
        detail.update(self.details.get(number, {}))
        result = self.results.get(number, MilestoneStatus.COMPLETE)
        if isinstance(result, Exception):
            raise result
        return result

    async def run_git_amend(self, project_path, logger):
        self.amend_calls.append((project_path, logger))
        state_file = project_path / ".ai" / "foreman_state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.cursors_at_amend.append(state.get("last_processed_milestone"))
        if isinstance(self.amend_result, Exception):
            raise self.amend_result
        return self.amend_result


@pytest.fixture
def repo(monkeypatch):
    instance = RecordingRepository()

    def build(db_path):
        instance.requested_db_path = db_path
        return instance

    monkeypatch.setattr(foreman.persistence, "ThreadRepository", build)
    return instance


@pytest.fixture
def seams(monkeypatch):
    fake = FakeSeams()
    monkeypatch.setattr(foreman, "_run_milestone", fake.run_milestone)
    monkeypatch.setattr(foreman, "_run_git_amend", fake.run_git_amend)
    return fake


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(
        foreman.config_loader, "get_default_claude_model", lambda: "default-model"
    )
    monkeypatch.setattr(
        foreman.config_loader, "get_default_claude_effort", lambda: None
    )
    return tmp_path


def make_project(root, *numbers):
    project = root / "data" / PROJECT
    milestones = project / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for number in numbers:
        (milestones / f"MILESTONE_{number}.md").write_text("spec", encoding="utf-8")
    return project


def state_file(project):
    return project / ".ai" / "foreman_state.json"


def seed_state(project, state):
    state_file(project).parent.mkdir(parents=True, exist_ok=True)
    state_file(project).write_text(json.dumps(state), encoding="utf-8")


def load_state(project):
    return json.loads(state_file(project).read_text(encoding="utf-8"))


def events(project, thread_id=THREAD_ID):
    log = project / ".claude" / f"{thread_id}.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_milestone_status_members():
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert len(MilestoneStatus) == 5
    assert "PHASE3_PENDING" not in MilestoneStatus.__members__
    assert MilestoneStatus.TIMEOUT == "timeout"
    assert json.dumps(MilestoneStatus.COMPLETE) == '"complete"'


class TestResolveProjectRoot:
    def test_env_wins(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "framework"))
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == tmp_path / "framework"

    @pytest.mark.parametrize("app_exists", [True, False])
    def test_empty_env_is_ignored(self, tmp_path, monkeypatch, app_exists):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: app_exists)

        expected = Path("/app") if app_exists else tmp_path
        assert foreman._resolve_project_root() == expected

    def test_app_tier_is_used_from_another_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_is_the_last_tier(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)

        assert foreman._resolve_project_root() == tmp_path


class TestDiscoverMilestones:
    def test_returns_tuples_sorted_by_number(self, tmp_path):
        project = make_project(tmp_path, 10, 2, 1)
        directory = project / ".ai" / "milestones"

        found = foreman.discover_milestones(directory)

        assert found == [
            (1, directory / "MILESTONE_1.md"),
            (2, directory / "MILESTONE_2.md"),
            (10, directory / "MILESTONE_10.md"),
        ]

    def test_decoys_are_rejected(self, tmp_path):
        project = make_project(tmp_path, 3)
        directory = project / ".ai" / "milestones"
        for name in (
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
            "MILESTONE_4.md\n",
        ):
            (directory / name).write_text("decoy", encoding="utf-8")

        assert foreman.discover_milestones(directory) == [
            (3, directory / "MILESTONE_3.md")
        ]

    def test_cursor_filters_processed_milestones(self, tmp_path):
        project = make_project(tmp_path, 1, 2, 3)
        directory = project / ".ai" / "milestones"
        seed_state(project, {"last_processed_milestone": 2})

        filtered = foreman.discover_milestones(directory, project_path=project)
        unfiltered = foreman.discover_milestones(directory)

        assert filtered == [(3, directory / "MILESTONE_3.md")]
        assert [number for number, _ in unfiltered] == [1, 2, 3]

    @pytest.mark.parametrize(
        "state",
        [None, {}, {"last_processed_milestone": "2"}, {"last_processed_milestone": 2.0}],
    )
    def test_missing_or_non_int_cursor_does_not_filter(self, tmp_path, state):
        project = make_project(tmp_path, 1, 2, 3)
        directory = project / ".ai" / "milestones"
        if state is not None:
            seed_state(project, state)

        found = foreman.discover_milestones(directory, project_path=project)

        assert [number for number, _ in found] == [1, 2, 3]


class TestStateFileWrites:
    def test_write_creates_the_directory_and_round_trips(self, tmp_path):
        project = tmp_path / "project"

        foreman._write_state(project, {"last_processed_milestone": 4})

        assert foreman._read_state(project) == {"last_processed_milestone": 4}
        assert foreman._read_cursor(project) == 4

    def test_a_failed_replace_leaves_the_previous_state_intact(
        self, tmp_path, monkeypatch
    ):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})

        def fail(source, destination):
            raise OSError("replace failed")

        with monkeypatch.context() as patched:
            patched.setattr(foreman.os, "replace", fail)
            with pytest.raises(OSError, match="replace failed"):
                foreman._write_state(tmp_path, {"last_processed_milestone": 2})
            assert foreman._read_state(tmp_path) == {"last_processed_milestone": 1}

        foreman._write_state(tmp_path, {"last_processed_milestone": 3})

        assert foreman._read_state(tmp_path) == {"last_processed_milestone": 3}
        assert [p.name for p in (tmp_path / ".ai").iterdir()] == ["foreman_state.json"]

    @pytest.mark.parametrize("value", [True, False])
    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path, value):
        seed_state(
            tmp_path,
            {
                "last_processed_milestone": value,
                "operator_review": {"milestone": value, "summary": "s"},
            },
        )

        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_operator_review_entry_is_returned(self, tmp_path):
        entry = {"milestone": 2, "summary": "s"}
        seed_state(tmp_path, {"operator_review": entry})

        assert foreman._read_operator_review(tmp_path) == entry

    @pytest.mark.parametrize("entry", [None, "2", [2], {}, {"milestone": "2"}])
    def test_malformed_operator_review_reads_as_none(self, tmp_path, entry):
        seed_state(tmp_path, {"operator_review": entry})

        assert foreman._read_operator_review(tmp_path) is None

    def test_missing_file_and_non_mapping_read_as_empty(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}

        seed_state(tmp_path, [1, 2])

        assert foreman._read_state(tmp_path) == {}

    @pytest.mark.parametrize("reader", ["_read_state", "_read_cursor"])
    def test_corrupt_json_propagates(self, tmp_path, reader):
        (tmp_path / ".ai").mkdir()
        state_file(tmp_path).write_text("{not json", encoding="utf-8")

        with pytest.raises(json.JSONDecodeError):
            getattr(foreman, reader)(tmp_path)


@pytest.mark.parametrize(
    ("phase1_model", "model_map", "model", "expected"),
    [
        ("flag", {3: "mapped", "default": "fallback"}, "base", "mapped"),
        ("flag", {4: "other", "default": "fallback"}, "base", "fallback"),
        ("flag", {3: None, "default": "fallback"}, "base", "fallback"),
        ("flag", {3: None, "default": None}, "base", "flag"),
        ("flag", {"3": "string-key"}, "base", "flag"),
        ("flag", None, "base", "flag"),
        (None, {}, "base", "base"),
        (None, None, None, None),
    ],
)
def test_resolve_phase1_model_precedence(phase1_model, model_map, model, expected):
    assert foreman.resolve_phase1_model(3, phase1_model, model_map, model) == expected


@pytest.mark.parametrize(
    ("phase1_effort", "effort", "expected"),
    [("high", "low", "high"), (None, "low", "low"), (None, None, None)],
)
def test_resolve_phase1_effort(phase1_effort, effort, expected):
    assert foreman.resolve_phase1_effort(phase1_effort, effort) == expected


class TestRunForemanValidationAndPaths:
    async def test_malformed_thread_id_is_rejected(self, root, repo, seams):
        make_project(root, 1)

        with pytest.raises(ValueError):
            await foreman.run_foreman("not-a-uuid", PROJECT)

        assert repo.requested_db_path is None

    async def test_missing_project_directory(self, root, repo, seams):
        with pytest.raises(FileNotFoundError) as excinfo:
            await foreman.run_foreman(THREAD_ID, PROJECT)

        assert str(excinfo.value) == (
            f"project directory not found: {root / 'data' / PROJECT}"
        )

    async def test_missing_milestones_directory(self, root, repo, seams):
        (root / "data" / PROJECT).mkdir(parents=True)

        with pytest.raises(FileNotFoundError) as excinfo:
            await foreman.run_foreman(THREAD_ID, PROJECT)

        expected = root / "data" / PROJECT / ".ai" / "milestones"
        assert str(excinfo.value) == f"milestones directory not found: {expected}"

    async def test_database_sits_at_framework_root(self, root, repo, seams):
        make_project(root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert repo.requested_db_path == str((root / "data" / "threads.db").absolute())
        assert repo.closed

    async def test_repo_closed_when_milestone_raises(self, root, repo, seams):
        make_project(root, 1)
        seams.results[1] = RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await foreman.run_foreman(THREAD_ID, PROJECT)

        assert repo.closed

    async def test_start_and_end_payloads_are_flat(
        self, root, repo, seams, monkeypatch
    ):
        project = make_project(root, 7)
        seams.details[7] = {"phase": 1, "returncode": 3}
        seams.results[7] = MilestoneStatus.PHASE1_FAILED
        ticks = iter([10.0, 13.456])
        monkeypatch.setattr(
            foreman, "time", SimpleNamespace(monotonic=lambda: next(ticks))
        )

        await foreman.run_foreman(
            THREAD_ID,
            PROJECT,
            model="base",
            phase1_model_map={7: "mapped"},
            effort="low",
            phase1_effort="high",
        )

        start, end = events(project)
        assert start.pop("timestamp")
        assert end.pop("timestamp")
        assert start == {
            "thread_id": THREAD_ID,
            "event_type": "MILESTONE_START",
            "milestone_index": 7,
            "milestone_name": "MILESTONE_7",
            "container": "demo-delta-1",
            "model": "base",
            "phase1_model": "mapped",
            "effort": "low",
            "phase1_effort": "high",
        }
        assert end == {
            "thread_id": THREAD_ID,
            "event_type": "MILESTONE_END",
            "milestone_index": 7,
            "milestone_name": "MILESTONE_7",
            "status": "phase1_failed",
            "duration_seconds": 3.46,
            "phase": 1,
            "returncode": 3,
        }

    async def test_duration_is_timed_per_milestone(
        self, root, repo, seams, monkeypatch
    ):
        project = make_project(root, 1, 2)
        ticks = iter([10.0, 15.0, 100.0, 101.0])
        monkeypatch.setattr(
            foreman, "time", SimpleNamespace(monotonic=lambda: next(ticks))
        )

        await foreman.run_foreman(THREAD_ID, PROJECT)

        durations = [
            e["duration_seconds"]
            for e in events(project)
            if e["event_type"] == "MILESTONE_END"
        ]
        assert durations == [5.0, 1.0]

    async def test_seam_receives_the_resolved_arguments(self, root, repo, seams):
        project = make_project(root, 1)
        upper = THREAD_ID.upper()
        assert upper != THREAD_ID
        model_map = {"default": "mapped"}

        await foreman.run_foreman(
            upper,
            PROJECT,
            container_name="box",
            model="base",
            timeout=99,
            phase1_model="p1",
            phase1_model_map=model_map,
            effort="low",
            phase1_effort="high",
        )

        [(args, kwargs)] = seams.milestone_calls
        assert args == (
            1,
            project / ".ai" / "milestones" / "MILESTONE_1.md",
            THREAD_ID,
            project,
            "base",
            "p1",
            model_map,
            "box",
            99,
            foreman.logger,
            {},
        )
        assert kwargs == {"effort": "low", "phase1_effort": "high"}
        assert seams.amend_calls == [(project, foreman.logger)]

    @pytest.mark.parametrize("configured_effort", ["medium", None])
    async def test_unset_model_and_effort_come_from_config(
        self, root, repo, seams, monkeypatch, configured_effort
    ):
        make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_default_claude_effort",
            lambda: configured_effort,
        )

        await foreman.run_foreman(THREAD_ID, PROJECT)

        [(args, kwargs)] = seams.milestone_calls
        assert args[4] == "default-model"
        assert args[7] == "demo-delta-1"
        assert kwargs == {"effort": configured_effort, "phase1_effort": None}


class TestThreadRow:
    async def test_read_miss_creates_the_row_and_warns(
        self, root, repo, seams, caplog
    ):
        make_project(root, 1)

        await foreman.run_foreman(THREAD_ID.upper(), PROJECT)

        assert messages(caplog, logging.WARNING) == [
            f"thread {THREAD_ID} not found in {root / 'data' / 'threads.db'} "
            "\N{EM DASH} seeding a new row (no Plan CLI seed for this UUID)"
        ]
        assert repo.rows_at_close == [(THREAD_ID, "complete")]

    async def test_seeded_row_is_read_by_its_canonical_uuid(
        self, root, repo, seams, caplog
    ):
        make_project(root, 1)
        await repo.create(uuid=THREAD_ID)
        upper = THREAD_ID.upper()
        assert upper != THREAD_ID

        assert await foreman.run_foreman(upper, PROJECT) == 0

        assert messages(caplog, logging.WARNING) == []
        assert repo.rows_at_close == [(THREAD_ID, "complete")]

    async def test_events_land_in_the_thread_rows_uuid_file(self, root, repo, seams):
        project = make_project(root, 1)
        upper = THREAD_ID.upper()
        assert upper != THREAD_ID

        await foreman.run_foreman(upper, PROJECT)

        assert [p.name for p in (project / ".claude").iterdir()] == [
            f"{THREAD_ID}.jsonl"
        ]
        assert [e["thread_id"] for e in events(project)] == [THREAD_ID, THREAD_ID]


class TestRunForemanLoop:
    async def test_empty_list_prints_and_returns_zero(
        self, root, repo, seams, capsys
    ):
        make_project(root)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert capsys.readouterr().out == EMPTY_LINE
        assert seams.milestone_calls == []
        assert repo.closed

    async def test_processed_milestones_are_not_run_again(self, root, repo, seams):
        project = make_project(root, 1, 2, 3)
        seed_state(project, {"last_processed_milestone": 1})

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert seams.milestones_run == [2, 3]
        assert load_state(project) == {"last_processed_milestone": 3}

    async def test_cursor_written_before_amend(self, root, repo, seams):
        make_project(root, 1, 2)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        assert seams.cursors_at_amend == [1, 2]

    async def test_state_file_preserves_unrelated_keys(self, root, repo, seams):
        project = make_project(root, 1, 2, 3)
        seed_state(project, {"custom_key": "preserved", "phase3_pending": 1})

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert load_state(project) == {
            "custom_key": "preserved",
            "phase3_pending": 1,
            "last_processed_milestone": 3,
        }


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, root, repo, seams, caplog):
        make_project(root, 1, 2)
        seams.amend_result = 7

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert seams.milestones_run == [1, 2]
        assert (
            "commit amendment for milestone 2 exited 7 \N{EM DASH} continuing"
            in messages(caplog, logging.WARNING)
        )

    async def test_exception_warns_and_continues(self, root, repo, seams, caplog):
        make_project(root, 1, 2)
        seams.amend_result = RuntimeError("boom")

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert seams.milestones_run == [1, 2]
        assert (
            "commit amendment for milestone 2 raised RuntimeError('boom') "
            "\N{EM DASH} continuing" in messages(caplog, logging.WARNING)
        )


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [
            MilestoneStatus.PHASE1_FAILED,
            MilestoneStatus.PHASE2_FAILED,
            MilestoneStatus.TIMEOUT,
        ],
    )
    async def test_failure_stops_the_run(self, root, repo, seams, status):
        project = make_project(root, 1, 2)
        seams.results[1] = status

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert seams.milestones_run == [1]
        assert not state_file(project).exists()
        assert repo.statuses == [status.value]
        assert repo.rows_at_close == [(THREAD_ID, status.value)]
        assert seams.amend_calls == []


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, root, repo, seams):
        project = make_project(root, 1, 2)
        seams.results[1] = MilestoneStatus.PAUSED_USAGE_LIMIT

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        assert seams.milestones_run == [1]
        assert not state_file(project).exists()
        assert repo.rows_at_close == [(THREAD_ID, "paused_usage_limit")]
        assert seams.amend_calls == []


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(
        self, root, repo, seams, caplog
    ):
        project = make_project(root, 1, 2)
        seams.details[1] = {"operator_review": "check the seam"}

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        assert seams.milestones_run == [1]
        assert len(seams.amend_calls) == 1
        assert load_state(project) == {
            "last_processed_milestone": 1,
            "operator_review": {"milestone": 1, "summary": "check the seam"},
        }
        assert repo.statuses[-1] == "complete"
        assert messages(caplog, logging.ERROR) == [
            "===== FOREMAN PAUSED (operator review) \N{EM DASH} milestone 1 ===== "
            "check the seam. Milestone 1 is committed and the cursor advanced; read "
            '.ai/RETROSPECTIVE.md \N{SECTION SIGN} "Operator Review Requested" for '
            "milestone 1, act, and re-run the Foreman to resume from milestone 2. "
            "======"
        ]

    @pytest.mark.parametrize("cursor", [{}, {"last_processed_milestone": 0}])
    async def test_unacknowledged_review_is_not_cleared(
        self, root, repo, seams, cursor
    ):
        project = make_project(root, 1)
        state = {"operator_review": {"milestone": 1, "summary": "s"}, **cursor}
        seed_state(project, state)
        seams.results[1] = MilestoneStatus.PHASE1_FAILED

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert load_state(project) == state


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(
        self, root, repo, seams, caplog
    ):
        caplog.set_level(logging.INFO)
        project = make_project(root, 1, 2)
        seed_state(
            project,
            {
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 1, "summary": "s"},
            },
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert seams.milestones_run == [2]
        assert load_state(project) == {"last_processed_milestone": 2}
        assert (
            "Resuming past operator review requested at milestone 1"
            in messages(caplog, logging.INFO)
        )


async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
    root, repo, seams, capsys
):
    project = make_project(root, 1)
    seed_state(
        project,
        {
            "last_processed_milestone": 1,
            "operator_review": {"milestone": 1, "summary": "s"},
        },
    )

    assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

    assert capsys.readouterr().out == EMPTY_LINE
    assert load_state(project) == {"last_processed_milestone": 1}
    assert seams.milestone_calls == []


class TestLazyExports:
    def test_foreman_exports_are_added_and_none_removed(self):
        registry = app.orchestrator._LAZY_IMPORTS

        assert PRIOR_LAZY_IMPORTS.items() <= registry.items()
        for name in ("run_foreman", "discover_milestones"):
            assert registry[name] == "app.orchestrator.foreman"
            assert getattr(app.orchestrator, name) is getattr(foreman, name)


# Direct tests of the per-milestone execution body.

CALLER_LOGGER = "test.milestone.caller"
SUBJECT = "feat: MILESTONE_3 - Example Title"
OK = (0, "ok", "")
LIMIT_MESSAGE = "usage limit reached"
REAL_BUILD_PHASE2_PROMPT = foreman._build_phase2_prompt


class MilestoneHarness:
    """Fakes around one direct ``_run_milestone`` call."""

    def __init__(self, project, monkeypatch):
        self.project = project
        self.detail = {}
        self.cli = AsyncMock(side_effect=[OK, OK])
        self.build1 = Mock(return_value="phase 1 prompt")
        self.build2 = Mock(return_value="phase 2 prompt")
        self.intent = AsyncMock(return_value=0)
        self.commit = AsyncMock(return_value=(0, SUBJECT))
        self.gate = AsyncMock(return_value=(True, SUBJECT))
        self.amend = AsyncMock(return_value=0)

        # One record of every call, to assert the order of the steps.
        self.order = Mock()
        for name, target, attribute in (
            ("cli", foreman.tools, "invoke_claude_cli"),
            ("build1", foreman, "_build_phase1_prompt"),
            ("build2", foreman, "_build_phase2_prompt"),
            ("intent", foreman, "_run_git_intent_to_add"),
            ("commit", foreman, "_run_git_commit"),
            ("gate", foreman, "_verify_canonical_commit"),
            ("amend", foreman, "_run_git_amend"),
        ):
            fake = getattr(self, name)
            self.order.attach_mock(fake, name)
            monkeypatch.setattr(target, attribute, fake)

        recovery = config_loader.RecoveryConfig(
            api_retry_max=0,
            api_retry_base_delay_seconds=0,
            usage_limit_wait_cap_minutes=0,
        )
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config", lambda: recovery
        )

    @property
    def steps(self):
        return [name for name, _, _ in self.order.mock_calls]

    def milestone_path(self, number):
        return self.project / ".ai" / "milestones" / f"MILESTONE_{number}.md"

    async def run(
        self,
        number=3,
        model="run-model",
        phase1_model=None,
        phase1_model_map=None,
        timeout=7,
        **efforts,
    ):
        return await foreman._run_milestone(
            number,
            self.milestone_path(number),
            THREAD_ID,
            self.project,
            model,
            phase1_model,
            phase1_model_map,
            "demo-delta-1",
            timeout,
            logging.getLogger(CALLER_LOGGER),
            self.detail,
            **efforts,
        )


@pytest.fixture
def harness(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    return MilestoneHarness(make_project(tmp_path, 2, 3), monkeypatch)


def logged(caplog, level):
    """Return the messages the caller's logger received at ``level``."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == CALLER_LOGGER and r.levelno == level
    ]


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        extract = foreman._extract_operator_review
        sentinel = "OPERATOR REVIEW REQUESTED:"

        assert extract(f"  {sentinel} foo") == "foo"
        assert extract(f"**{sentinel}**") is None
        assert extract(f"`{sentinel} foo`") is None
        assert extract(f"{sentinel} first\ntext\n{sentinel} second\nend") == "second"
        long_summary = "a" * 300 + "b" * 100
        assert extract(f"{sentinel} {long_summary}") == "a" * 300
        assert extract(sentinel) == "(no summary given)"
        assert extract(f"{sentinel}   ") == "(no summary given)"
        assert extract(f"{sentinel} first\n{sentinel}") == "(no summary given)"
        assert extract("no request here") is None
        assert extract("") is None


class TestRunMilestoneFlow:
    async def test_clean_run_commits_and_completes(self, harness, caplog):
        assert await harness.run() == MilestoneStatus.COMPLETE

        assert harness.detail == {}
        harness.commit.assert_awaited_once_with(
            harness.project,
            3,
            harness.milestone_path(3),
            logging.getLogger(CALLER_LOGGER),
        )
        harness.gate.assert_awaited_once_with(harness.project, 3)
        harness.amend.assert_not_awaited()
        info = logged(caplog, logging.INFO)
        assert f"MILESTONE 3 committed: {SUBJECT}" in info
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {SUBJECT})" in info
        assert logged(caplog, logging.WARNING) == []
        assert logged(caplog, logging.ERROR) == []

    async def test_prompts_are_built_and_sent_in_order(self, harness):
        await harness.run()

        assert harness.steps == [
            "build1",
            "cli",
            "intent",
            "build2",
            "cli",
            "commit",
            "gate",
        ]
        harness.build1.assert_called_once_with(3, harness.milestone_path(3))
        number, path, phase1_stdout, duration = harness.build2.call_args.args
        assert (number, path, phase1_stdout) == (3, harness.milestone_path(3), "ok")
        assert duration >= 0
        assert [c.kwargs["prompt"] for c in harness.cli.call_args_list] == [
            "phase 1 prompt",
            "phase 2 prompt",
        ]
        assert [c.kwargs["timeout"] for c in harness.cli.call_args_list] == [7, 7]

    async def test_no_phase3_executed(self, harness):
        assert await harness.run() == MilestoneStatus.COMPLETE

        assert harness.cli.await_count == 2
        assert not [key for key in harness.detail if key.startswith("phase_3_")]

    async def test_phase1_failure(self, harness, caplog):
        harness.cli.side_effect = [(3, "", "boom")]

        assert await harness.run() == MilestoneStatus.PHASE1_FAILED

        assert harness.detail == {"phase": 1, "returncode": 3}
        assert harness.cli.await_count == 1
        harness.commit.assert_not_awaited()
        assert logged(caplog, logging.ERROR) == [
            "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'"
        ]

    async def test_phase2_failure(self, harness, caplog):
        harness.cli.side_effect = [OK, (5, "", "bad")]

        assert await harness.run() == MilestoneStatus.PHASE2_FAILED

        assert harness.detail == {"phase": 2, "returncode": 5}
        harness.commit.assert_not_awaited()
        harness.gate.assert_not_awaited()
        assert logged(caplog, logging.ERROR) == [
            "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'"
        ]

    async def test_failed_line_bounds_the_stderr_tail(self, harness, caplog):
        harness.cli.side_effect = [(3, "", "x" * 400 + "y" * 500)]

        await harness.run()

        assert logged(caplog, logging.ERROR) == [
            f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}"
        ]

    async def test_phase1_pause_detail_attribution(self, harness):
        harness.cli.side_effect = [(1, LIMIT_MESSAGE, "")]

        assert await harness.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        assert harness.detail == {
            "phase": 1,
            "returncode": 1,
            "reason": "usage_limit_pause",
        }
        assert harness.cli.await_count == 1

    async def test_phase2_pause_detail_attribution(self, harness):
        harness.cli.side_effect = [OK, (1, LIMIT_MESSAGE, "")]

        assert await harness.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        assert harness.detail["phase"] == 2
        assert harness.detail["reason"] == "usage_limit_pause"
        assert harness.detail["returncode"] == 1
        assert "timed_out" not in harness.detail
        harness.commit.assert_not_awaited()

    async def test_phase2_timeout_payload(self, harness):
        harness.cli.side_effect = [OK, asyncio.TimeoutError()]

        assert await harness.run() == MilestoneStatus.TIMEOUT

        assert harness.detail == {"phase": 2, "returncode": None, "timed_out": True}
        harness.commit.assert_not_awaited()

    async def test_git_commit_failure_ends_milestone(self, harness, caplog):
        harness.commit.return_value = (1, SUBJECT)

        assert await harness.run() == MilestoneStatus.PHASE2_FAILED

        assert harness.detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": SUBJECT,
        }
        harness.gate.assert_not_awaited()
        assert logged(caplog, logging.ERROR) == [
            "MILESTONE 3 commit FAILED with exit code 1 "
            "(subject 'feat: MILESTONE_3 - Example Title'). Cursor not advanced."
        ]

    async def test_written_subject_absent_on_complete(self, harness):
        assert await harness.run() == MilestoneStatus.COMPLETE

        assert "written_subject" not in harness.detail
        assert "reason" not in harness.detail

    async def test_canonical_commit_gate_failure_detail(self, harness, caplog):
        harness.cli.side_effect = [OK, (0, "OPERATOR REVIEW REQUESTED: look here", "")]
        harness.gate.return_value = (False, "wip: something else")

        assert await harness.run() == MilestoneStatus.PHASE2_FAILED

        assert harness.detail.pop("operator_review") == "look here"
        assert harness.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "wip: something else",
        }
        assert logged(caplog, logging.ERROR) == [
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: wip: something else\n"
            "Cursor not advanced."
        ]
        assert not [
            line for line in logged(caplog, logging.INFO) if "PASSED" in line
        ]

    async def test_completed_milestone_leaves_the_project_paths_alone(self, harness):
        before = sorted(harness.project.rglob("*"))

        assert await harness.run() == MilestoneStatus.COMPLETE

        assert sorted(harness.project.rglob("*")) == before
        assert not (harness.project / ".ai" / "foreman_session.log").exists()


class TestRunMilestoneOperatorReview:
    async def test_phase1_sentinel_is_ignored(self, harness):
        harness.cli.side_effect = [(0, "OPERATOR REVIEW REQUESTED: early", ""), OK]

        assert await harness.run() == MilestoneStatus.COMPLETE

        assert "operator_review" not in harness.detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(
        self, harness, caplog
    ):
        harness.cli.side_effect = [OK, (0, "OPERATOR REVIEW REQUESTED: the seam", "")]

        assert await harness.run() == MilestoneStatus.COMPLETE

        assert harness.detail == {"operator_review": "the seam"}
        harness.commit.assert_awaited_once()
        harness.gate.assert_awaited_once()
        assert logged(caplog, logging.WARNING) == [
            "MILESTONE 3 Phase 2 requested operator review: the seam"
        ]


class TestRunMilestoneDispatch:
    async def test_both_phases_receive_the_target_persona_path(self, harness):
        await harness.run()

        expected = str(
            Path(harness.project)
            / "blueprints"
            / "personas"
            / "CLAUDE_CODING_AGENT.md"
        )
        assert [c.kwargs["persona_file"] for c in harness.cli.call_args_list] == [
            expected,
            expected,
        ]

    async def test_every_phase_pins_project_path_as_cwd(self, harness):
        await harness.run()

        assert harness.cli.await_count == 2
        for call in harness.cli.call_args_list:
            assert call.kwargs["project_path"] == str(harness.project)
            assert isinstance(call.kwargs["project_path"], str)

    @pytest.mark.parametrize(
        ("efforts", "expected", "dispatched"),
        [
            ({"effort": "high", "phase1_effort": "medium"}, ["medium", "high"], "medium"),
            ({"effort": "low"}, ["low", "low"], "low"),
            ({}, [None, None], "default"),
        ],
    )
    async def test_effort_parameter_threading(
        self, harness, caplog, efforts, expected, dispatched
    ):
        await harness.run(**efforts)

        assert [c.kwargs["effort"] for c in harness.cli.call_args_list] == expected
        assert (
            f"MILESTONE 3 Phase 1 model=run-model effort={dispatched}"
            in logged(caplog, logging.INFO)
        )

    async def test_dispatch_line_precedes_the_phase1_call(self, harness, caplog):
        harness.cli.side_effect = asyncio.TimeoutError()

        await harness.run()

        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in logged(
            caplog, logging.INFO
        )

    @pytest.mark.parametrize(
        ("overrides", "phase1"),
        [
            ({"phase1_model_map": {2: "sonnet"}}, "sonnet"),
            ({"phase1_model": "haiku"}, "haiku"),
            ({}, "run-model"),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(
        self, harness, caplog, overrides, phase1
    ):
        await harness.run(number=2, **overrides)

        assert (
            f"MILESTONE 2 Phase 1 model={phase1} effort=default"
            in logged(caplog, logging.INFO)
        )
        assert [c.kwargs["model"] for c in harness.cli.call_args_list] == [
            phase1,
            "run-model",
        ]

    async def test_phase2_prompt_carries_phase1_stdout(self, harness, monkeypatch):
        monkeypatch.setattr(foreman, "_build_phase2_prompt", REAL_BUILD_PHASE2_PROMPT)
        harness.cli.side_effect = [
            (0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"),
            OK,
        ]

        await harness.run()

        prompt = harness.cli.call_args_list[1].kwargs["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt
        assert "PHASE1-STDERR-MARK" not in prompt

    async def test_phase2_prompt_carries_phase1_duration(self, harness, monkeypatch):
        monkeypatch.setattr(foreman, "_build_phase2_prompt", REAL_BUILD_PHASE2_PROMPT)
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)

        async def slow_phase1(**kwargs):
            if harness.cli.await_count == 1:
                await asyncio.sleep(0.2)
            return OK

        harness.cli.side_effect = slow_phase1

        await harness.run()

        prompt = harness.cli.call_args_list[1].kwargs["prompt"]
        assert "NOTE: Phase 1 took" in prompt
        assert "Phase 1 completed in 0.0s" not in prompt


class TestRunMilestoneResultLines:
    async def test_phase_exit_code_and_duration_lines(self, harness, caplog):
        await harness.run()

        for phase in (1, 2):
            pattern = (
                rf"MILESTONE 3 Phase {phase} exit_code=0 duration=\d+\.\ds "
                r"stdout_tail='ok' stderr_tail=''"
            )
            matches = [
                line
                for line in logged(caplog, logging.INFO)
                if re.fullmatch(pattern, line)
            ]
            assert len(matches) == 1

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, harness, caplog, phase):
        harness.cli.side_effect = [OK] * (phase - 1) + [asyncio.TimeoutError()]

        assert await harness.run() == MilestoneStatus.TIMEOUT

        assert harness.detail == {
            "phase": phase,
            "returncode": None,
            "timed_out": True,
        }
        [error] = logged(caplog, logging.ERROR)
        assert re.fullmatch(
            rf"MILESTONE 3 Phase {phase} TIMEOUT after \d+\.\ds \(limit=7s\)", error
        )
        assert not [
            r
            for r in caplog.records
            if f"Phase {phase} exit_code=" in r.getMessage()
        ]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_still_logs_its_result_line(
        self, harness, caplog, phase
    ):
        harness.cli.side_effect = [OK] * (phase - 1) + [(3, "out", "boom")]

        await harness.run()

        [line] = [
            line
            for line in logged(caplog, logging.INFO)
            if line.startswith(f"MILESTONE 3 Phase {phase} exit_code=3 ")
        ]
        assert line.endswith(" stdout_tail='out' stderr_tail='boom'")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_still_logs_its_result_line(
        self, harness, caplog, phase
    ):
        harness.cli.side_effect = [OK] * (phase - 1) + [(1, LIMIT_MESSAGE, "")]

        assert await harness.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        [line] = [
            line
            for line in logged(caplog, logging.INFO)
            if line.startswith(f"MILESTONE 3 Phase {phase} exit_code=1 ")
        ]
        assert f" stdout_tail={LIMIT_MESSAGE!r} " in line

    async def test_result_line_bounds_both_tails(self, harness, caplog):
        stream = "x" * 400 + "y" * 500
        harness.cli.side_effect = [(3, stream, stream)]

        await harness.run()

        [line] = [
            line for line in logged(caplog, logging.INFO) if "exit_code=" in line
        ]
        assert line.endswith(f" stdout_tail={'y' * 500!r} stderr_tail={'y' * 500!r}")


class TestRunMilestoneIntentToAdd:
    async def test_called_once_between_the_phases(self, harness):
        await harness.run()

        harness.intent.assert_awaited_once_with(
            harness.project, logging.getLogger(CALLER_LOGGER)
        )
        steps = harness.steps
        first_cli = steps.index("cli")
        second_cli = steps.index("cli", first_cli + 1)
        assert first_cli < steps.index("intent") < steps.index("build2") < second_cli

    @pytest.mark.parametrize(
        "phase1",
        [(3, "", "boom"), asyncio.TimeoutError(), (1, LIMIT_MESSAGE, "")],
        ids=["failed", "timed_out", "paused"],
    )
    async def test_not_called_after_an_unfinished_phase1(self, harness, phase1):
        harness.cli.side_effect = [phase1]

        await harness.run()

        harness.intent.assert_not_awaited()

    async def test_an_exception_is_logged_and_the_milestone_goes_on(
        self, harness, caplog
    ):
        harness.intent.side_effect = RuntimeError("x")

        assert await harness.run() == MilestoneStatus.COMPLETE

        assert harness.cli.await_count == 2
        harness.commit.assert_awaited_once()
        assert logged(caplog, logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') \N{EM DASH} continuing"
        ]

    async def test_cancellation_is_not_swallowed(self, harness):
        harness.intent.side_effect = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await harness.run()

        assert harness.cli.await_count == 1


# The loop and the real execution body together. Only the CLI, the recovery
# settings and the git helpers are faked.


class TestSignatureDetectors:
    def test_invoke_with_recovery_signature(self):
        parameters = inspect.signature(foreman._invoke_with_recovery).parameters

        assert list(parameters) == [
            "prompt",
            "project_path",
            "milestone_number",
            "phase",
            "model",
            "timeout",
            "recovery",
            "effort",
        ]
        kinds = [p.kind for p in parameters.values()]
        assert kinds == [inspect.Parameter.POSITIONAL_OR_KEYWORD] + (
            [inspect.Parameter.KEYWORD_ONLY] * 7
        )
        assert "logger" not in parameters

    def test_run_git_amend_signature(self):
        signature = inspect.signature(foreman._run_git_amend)

        assert list(signature.parameters) == ["project_path", "logger"]
        assert signature.return_annotation is int

    def test_logger_is_named_for_its_module(self):
        assert foreman.logger.name == foreman.__name__

    def test_run_milestone_signature(self):
        parameters = inspect.signature(foreman._run_milestone).parameters

        assert list(parameters) == [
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
        for name in ("effort", "phase1_effort"):
            assert parameters[name].kind == inspect.Parameter.KEYWORD_ONLY
            assert parameters[name].default is None


@pytest.fixture
def boundaries(monkeypatch):
    """Fake what lies outside the process, and leave ``_run_milestone`` real."""
    fakes = SimpleNamespace(
        cli=AsyncMock(return_value=OK),
        commit=AsyncMock(return_value=(0, "feat: MILESTONE_1")),
        gate=AsyncMock(return_value=(True, "feat: MILESTONE_1")),
        amend=AsyncMock(return_value=0),
        intent=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fakes.cli)
    monkeypatch.setattr(foreman, "_run_git_commit", fakes.commit)
    monkeypatch.setattr(foreman, "_verify_canonical_commit", fakes.gate)
    monkeypatch.setattr(foreman, "_run_git_amend", fakes.amend)
    monkeypatch.setattr(foreman, "_run_git_intent_to_add", fakes.intent)
    recovery = config_loader.RecoveryConfig(
        api_retry_max=0,
        api_retry_base_delay_seconds=0,
        usage_limit_wait_cap_minutes=0,
    )
    monkeypatch.setattr(foreman.config_loader, "get_recovery_config", lambda: recovery)
    return fakes


@pytest.fixture
def milestone_spy(monkeypatch):
    """Record what ``_run_milestone`` receives, then run the real one."""
    real = foreman._run_milestone
    calls = []

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return await real(*args, **kwargs)

    monkeypatch.setattr(foreman, "_run_milestone", spy)
    return calls


@pytest.fixture
def file_root(root, monkeypatch):
    """A framework root whose ``data/threads.db`` is a real file.

    ``:memory:`` dies with its connection, so it cannot show that a second
    connection sees what ``run_foreman`` wrote.
    """
    monkeypatch.setattr(foreman, "_resolve_project_root", lambda: root)
    return root


async def read_back(root, thread_uuid):
    """Read a thread row over a new connection to the file database."""
    reader = persistence.ThreadRepository(db_path=str(root / "data" / "threads.db"))
    try:
        return await reader.read(thread_uuid)
    finally:
        await reader.close()


def thread_uuids(root):
    with closing(sqlite3.connect(root / "data" / "threads.db")) as connection:
        return [row[0] for row in connection.execute("SELECT uuid FROM threads")]


def last_end(project):
    return [e for e in events(project) if e["event_type"] == "MILESTONE_END"][-1]


class TestCrossConnectionPersistence:
    async def test_read_miss_row_is_seen_by_a_second_repository(
        self, file_root, boundaries
    ):
        make_project(file_root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert await read_back(file_root, THREAD_ID) is not None

    async def test_upper_case_uuid_is_stored_and_found_canonically(
        self, file_root, boundaries, caplog
    ):
        make_project(file_root, 1)
        upper = THREAD_ID.upper()
        assert upper != THREAD_ID

        assert await foreman.run_foreman(upper, PROJECT) == 0

        assert await read_back(file_root, THREAD_ID) is not None
        assert [m for m in messages(caplog, logging.WARNING) if "not found" in m]
        caplog.clear()

        assert await foreman.run_foreman(upper, PROJECT) == 0

        assert not [m for m in messages(caplog, logging.WARNING) if "not found" in m]
        assert thread_uuids(file_root) == [THREAD_ID]


class TestTimeoutPropagation:
    async def test_explicit_timeout_reaches_the_cli(self, root, repo, boundaries):
        make_project(root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT, timeout=4321) == 0

        assert [c.kwargs["timeout"] for c in boundaries.cli.call_args_list] == [
            4321,
            4321,
        ]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(
        self, root, repo, boundaries, monkeypatch
    ):
        make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_model", lambda: "cfg-model"
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert [c.kwargs["model"] for c in boundaries.cli.call_args_list] == [
            "cfg-model",
            "cfg-model",
        ]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, file_root, boundaries):
        project = make_project(file_root, 1, 2)
        boundaries.cli.side_effect = [OK, OK, (9, "", "err")]

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        end = last_end(project)
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        row = await read_back(file_root, THREAD_ID)
        assert row.status == "phase1_failed"

    async def test_phase2_usage_limit_pauses_the_run(self, root, repo, boundaries):
        project = make_project(root, 1)
        boundaries.cli.side_effect = [OK, (1, LIMIT_MESSAGE, "")]

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        assert not state_file(project).exists()
        end = last_end(project)
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1

    async def test_green_milestone_completes(self, root, repo, boundaries):
        project = make_project(root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert boundaries.cli.await_count == 2
        end = last_end(project)
        assert end["status"] == "complete"
        assert not [key for key in end if key.startswith("phase_3")]
        assert load_state(project)["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure(
        self, root, repo, boundaries, monkeypatch, caplog
    ):
        project = make_project(root, 1)
        monkeypatch.setattr(
            foreman,
            "_verify_canonical_commit",
            AsyncMock(return_value=(False, "wip: something else")),
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert not state_file(project).exists()
        end = last_end(project)
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "wip: something else"
        assert [
            r
            for r in caplog.records
            if r.name == foreman.logger.name
            and r.levelno == logging.ERROR
            and "PHASE 2 COMPLETION CHECK: FAILED" in r.getMessage()
            and "Cursor not advanced." in r.getMessage()
        ]

    async def test_amendment_receives_the_module_logger(self, root, repo, boundaries):
        project = make_project(root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        boundaries.amend.assert_awaited_once_with(project, foreman.logger)
        assert boundaries.amend.await_args.args[1] is foreman.logger


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(
        self, root, repo, boundaries, milestone_spy, monkeypatch
    ):
        project = make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_model", lambda: "cfg-model"
        )

        assert (
            await foreman.run_foreman(
                THREAD_ID,
                PROJECT,
                timeout=99,
                phase1_model="p1",
                phase1_model_map={1: "mapped"},
                phase1_effort="low",
            )
            == 0
        )

        [(args, kwargs)] = milestone_spy
        assert args == (
            1,
            project / ".ai" / "milestones" / "MILESTONE_1.md",
            THREAD_ID,
            project,
            "cfg-model",
            "p1",
            {1: "mapped"},
            f"{PROJECT}-delta-1",
            99,
            foreman.logger,
            {},
        )
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(
        self, root, repo, boundaries, milestone_spy
    ):
        project = make_project(root, 4)
        boundaries.cli.side_effect = [(0, "", ""), (7, "", "bad")]

        assert (
            await foreman.run_foreman(
                THREAD_ID,
                PROJECT,
                container_name="box",
                model="base",
                phase1_model="p1",
                effort="high",
                phase1_effort="low",
            )
            == 1
        )

        assert len(milestone_spy) == 1
        start, end = events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "box"
        assert start["model"] == "base"
        assert start["phase1_model"] == "p1"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)

    async def test_configured_and_explicit_effort_are_threaded(
        self, root, repo, boundaries, milestone_spy, monkeypatch
    ):
        project = make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_effort", lambda: "xhigh"
        )

        assert (
            await foreman.run_foreman(THREAD_ID, PROJECT, phase1_effort="low") == 0
        )

        start = events(project)[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        [(_, kwargs)] = milestone_spy
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}

    async def test_start_payload_carries_resolved_values(
        self, root, repo, boundaries, monkeypatch
    ):
        project = make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_effort", lambda: "xhigh"
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT, model="run-model") == 0

        start = events(project)[0]
        assert start["event_type"] == "MILESTONE_START"
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "run-model"
