"""Tests for the Foreman engine.

The run-loop tests fake both execution seams. The `_run_milestone` tests call it
directly, with the CLI and git faked. The integration tests at the end run the
loop through the real `_run_milestone`.
"""

import asyncio
import inspect
import json
import logging
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import MilestoneStatus

THREAD_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROJECT = "proj"
EMPTY_SIGNAL = "No unprocessed milestones found. Exiting.\n"

PRIOR_LAZY_IMPORT_KEYS = {
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
    "log_event",
    "MILESTONE_START",
    "MILESTONE_END",
}


class FakeMilestone:
    """Stands in for `_run_milestone`; records each call."""

    def __init__(self, status=MilestoneStatus.COMPLETE, detail=None, on_call=None):
        self.status = status
        self.detail = detail or {}
        self.on_call = on_call
        self.calls: list[dict] = []

    async def __call__(
        self,
        milestone_number,
        milestone_path,
        thread_id,
        project_path,
        model,
        phase1_model,
        phase1_model_map,
        container_name,
        timeout,
        logger,
        detail,
        *,
        effort=None,
        phase1_effort=None,
    ):
        self.calls.append(
            {
                "milestone_number": milestone_number,
                "milestone_path": milestone_path,
                "thread_id": thread_id,
                "project_path": project_path,
                "model": model,
                "phase1_model": phase1_model,
                "phase1_model_map": phase1_model_map,
                "container_name": container_name,
                "timeout": timeout,
                "detail_at_entry": dict(detail),
                "effort": effort,
                "phase1_effort": phase1_effort,
            }
        )
        detail.update(self.detail)
        if self.on_call is not None:
            self.on_call()
        return self.status

    @property
    def numbers(self):
        return [call["milestone_number"] for call in self.calls]


class FakeAmend:
    """Stands in for `_run_git_amend`; records the cursor on disk at each call."""

    def __init__(self, returncode=0, error=None):
        self.returncode = returncode
        self.error = error
        self.cursors_seen: list[int] = []

    async def __call__(self, project_path, logger):
        state = json.loads((project_path / ".ai" / "foreman_state.json").read_text())
        self.cursors_seen.append(state["last_processed_milestone"])
        if self.error is not None:
            raise self.error
        return self.returncode


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "dflt")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    return tmp_path


@pytest.fixture
def repos(monkeypatch):
    """Back every repository with `:memory:` and keep what it saw."""

    class MemoryRepository(foreman.persistence.ThreadRepository):
        instances: list = []
        seeds: list[str] = []

        def __init__(self, db_path):
            super().__init__(db_path=":memory:")
            self.requested_path = db_path
            self.read_uuids: list[str] = []
            self.created: list[str] = []
            self.rows: dict[str, str] = {}
            self.closed = False
            type(self).instances.append(self)

        async def _get_connection(self):
            first = self._connection is None
            connection = await super()._get_connection()
            if first:
                for seed in self.seeds:
                    await super().create(uuid=seed)
            return connection

        async def read(self, uuid):
            self.read_uuids.append(uuid)
            return await super().read(uuid)

        async def create(self, uuid=None):
            self.created.append(uuid)
            return await super().create(uuid=uuid)

        async def close(self):
            # A `:memory:` database dies with its connection, so read it first.
            if self._connection is not None:
                async with self._connection.execute(
                    "SELECT uuid, status FROM threads"
                ) as cursor:
                    self.rows = dict(await cursor.fetchall())
            await super().close()
            self.closed = True

    monkeypatch.setattr(foreman.persistence, "ThreadRepository", MemoryRepository)
    return MemoryRepository


def make_project(root: Path, *numbers: int, state: dict | None = None) -> Path:
    project = root / "data" / PROJECT
    milestones = project / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for number in numbers:
        (milestones / f"MILESTONE_{number}.md").write_text("spec\n")
    if state is not None:
        state_file(project).write_text(json.dumps(state))
    return project


def state_file(project: Path) -> Path:
    return project / ".ai" / "foreman_state.json"


def read_state(project: Path) -> dict:
    return json.loads(state_file(project).read_text())


def events(project: Path, thread_id: str = THREAD_ID) -> list[dict]:
    log = project / ".claude" / f"{thread_id}.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def use_seams(monkeypatch, milestone=None, amend=None):
    milestone = milestone or FakeMilestone()
    amend = amend or FakeAmend()
    monkeypatch.setattr(foreman, "_run_milestone", milestone)
    monkeypatch.setattr(foreman, "_run_git_amend", amend)
    return milestone, amend


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_milestone_status_members():
    assert {member.name: member.value for member in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert len(MilestoneStatus) == 5
    assert "PHASE3_PENDING" not in MilestoneStatus.__members__
    assert MilestoneStatus.TIMEOUT == "timeout"


def test_module_is_library_only():
    assert not hasattr(foreman, "main")
    assert not hasattr(foreman, "parse_arguments")


class TestResolvePhase1Model:
    @pytest.mark.parametrize(
        ("phase1_model", "model_map", "expected"),
        [
            ("p1", {1: "m1", "default": "mdef"}, "m1"),
            ("p1", {2: "m2", "default": "mdef"}, "mdef"),
            ("p1", {}, "p1"),
            ("p1", None, "p1"),
            (None, {}, "base"),
            (None, None, "base"),
            ("p1", {1: None, "default": "mdef"}, "mdef"),
            ("p1", {1: None, "default": None}, "p1"),
        ],
    )
    def test_precedence(self, phase1_model, model_map, expected):
        assert foreman.resolve_phase1_model(1, phase1_model, model_map, "base") == expected

    def test_none_values_are_skipped(self):
        model_map = {5: None, "default": None}

        assert foreman.resolve_phase1_model(5, None, model_map, "m") == "m"


class TestResolvePhase1Effort:
    @pytest.mark.parametrize(
        ("phase1_effort", "effort", "expected"),
        [("low", "high", "low"), (None, "high", "high"), (None, None, None)],
    )
    def test_precedence(self, phase1_effort, effort, expected):
        assert foreman.resolve_phase1_effort(phase1_effort, effort) == expected


class TestResolveProjectRoot:
    @pytest.fixture(autouse=True)
    def _elsewhere(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)

    def test_environment_variable_wins(self, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "/somewhere/else")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/somewhere/else")

    def test_empty_env_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)

        assert foreman._resolve_project_root() == tmp_path

    def test_app_root(self, monkeypatch):
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)

        assert foreman._resolve_project_root() == Path("/app")

    def test_working_directory_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)

        assert foreman._resolve_project_root() == tmp_path


class TestDiscoverMilestones:
    def test_shape_and_numeric_order(self, tmp_path):
        for name in ("MILESTONE_10.md", "MILESTONE_2.md"):
            (tmp_path / name).touch()

        found = foreman.discover_milestones(tmp_path)

        assert found == [
            (2, tmp_path / "MILESTONE_2.md"),
            (10, tmp_path / "MILESTONE_10.md"),
        ]
        for item in found:
            assert isinstance(item, tuple)
            assert isinstance(item[0], int)
            assert isinstance(item[1], Path)

    def test_only_whole_file_names_match(self, tmp_path):
        for name in (
            "MILESTONE_3.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
            "MILESTONE_4.md\n",
        ):
            (tmp_path / name).touch()

        assert foreman.discover_milestones(tmp_path) == [
            (3, tmp_path / "MILESTONE_3.md")
        ]

    @pytest.mark.parametrize(("cursor", "expected"), [(1, [2]), ("2", [1, 2])])
    def test_cursor_filtering(self, tmp_path, cursor, expected):
        project = make_project(tmp_path, 1, 2, state={"last_processed_milestone": cursor})
        milestones = project / ".ai" / "milestones"

        found = foreman.discover_milestones(milestones, project_path=project)

        assert [number for number, _ in found] == expected

    def test_without_project_path_nothing_is_filtered(self, tmp_path):
        project = make_project(tmp_path, 1, 2, state={"last_processed_milestone": 2})

        found = foreman.discover_milestones(project / ".ai" / "milestones")

        assert [number for number, _ in found] == [1, 2]


class TestStateFileWrites:
    def test_missing_file_reads_as_empty(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_write_creates_the_directory(self, tmp_path):
        foreman._write_state(tmp_path, {"last_processed_milestone": 4})

        assert foreman._read_cursor(tmp_path) == 4
        assert [p.name for p in (tmp_path / ".ai").iterdir()] == ["foreman_state.json"]

    def test_non_object_json_reads_as_empty(self, tmp_path):
        (tmp_path / ".ai").mkdir()
        state_file(tmp_path).write_text("[1, 2]")

        assert foreman._read_state(tmp_path) == {}

    def test_a_failed_replace_leaves_the_previous_state_intact(
        self, tmp_path, monkeypatch
    ):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})

        def fail(*args):
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(foreman.os, "replace", fail)
            with pytest.raises(OSError, match="disk full"):
                foreman._write_state(tmp_path, {"last_processed_milestone": 2})
            assert foreman._read_state(tmp_path) == {"last_processed_milestone": 1}

        foreman._write_state(tmp_path, {"last_processed_milestone": 3})

        assert foreman._read_state(tmp_path) == {"last_processed_milestone": 3}
        assert [p.name for p in (tmp_path / ".ai").iterdir()] == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {"last_processed_milestone": True, "operator_review": {"milestone": True}},
        )

        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    @pytest.mark.parametrize("reader", ["_read_state", "_read_cursor"])
    def test_corrupt_json_propagates(self, tmp_path, reader):
        (tmp_path / ".ai").mkdir()
        state_file(tmp_path).write_text("{not json")

        with pytest.raises(json.JSONDecodeError):
            getattr(foreman, reader)(tmp_path)

    async def test_state_file_preserves_unrelated_keys(self, root, repos, monkeypatch):
        project = make_project(
            root, 1, 2, 3, state={"custom_key": "preserved", "phase3_pending": 1}
        )
        milestone, _ = use_seams(monkeypatch)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert milestone.numbers == [1, 2, 3]
        assert read_state(project) == {
            "custom_key": "preserved",
            "phase3_pending": 1,
            "last_processed_milestone": 3,
        }


class TestRunForemanLoop:
    async def test_empty_list_signal(self, root, repos, monkeypatch, capsys):
        make_project(root)
        milestone, _ = use_seams(monkeypatch)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert capsys.readouterr().out == EMPTY_SIGNAL
        assert milestone.calls == []
        assert repos.instances[0].closed

    async def test_seam_arguments(self, root, repos, monkeypatch):
        project = make_project(root, 1, 2)
        milestone, _ = use_seams(
            monkeypatch, FakeMilestone(detail={"seen": True})
        )
        model_map = {2: "m2"}

        result = await foreman.run_foreman(
            THREAD_ID,
            PROJECT,
            timeout=99,
            phase1_model="p1",
            phase1_model_map=model_map,
            phase1_effort="low",
        )

        assert result == 0
        assert milestone.calls[0] == {
            "milestone_number": 1,
            "milestone_path": project / ".ai" / "milestones" / "MILESTONE_1.md",
            "thread_id": THREAD_ID,
            "project_path": project,
            "model": "dflt",
            "phase1_model": "p1",
            "phase1_model_map": model_map,
            "container_name": "proj-delta-1",
            "timeout": 99,
            "detail_at_entry": {},
            "effort": None,
            "phase1_effort": "low",
        }
        assert milestone.calls[1]["detail_at_entry"] == {}
        assert repos.instances[0].rows == {THREAD_ID: "complete"}
        starts = [e for e in events(project) if e["event_type"] == "MILESTONE_START"]
        assert [e["phase1_model"] for e in starts] == ["p1", "m2"]
        assert [e["model"] for e in starts] == ["dflt", "dflt"]
        assert [e["effort"] for e in starts] == [None, None]
        assert [e["phase1_effort"] for e in starts] == ["low", "low"]
        assert [e["container"] for e in starts] == ["proj-delta-1"] * 2

    async def test_explicit_values_are_not_replaced(self, root, repos, monkeypatch):
        make_project(root, 1)
        milestone, _ = use_seams(monkeypatch)

        await foreman.run_foreman(
            THREAD_ID, PROJECT, container_name="box", model="mine", effort="high"
        )

        call = milestone.calls[0]
        assert (call["container_name"], call["model"], call["effort"]) == (
            "box",
            "mine",
            "high",
        )

    async def test_configured_effort_is_the_default(self, root, repos, monkeypatch):
        make_project(root, 1)
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_effort", lambda: "max"
        )
        milestone, _ = use_seams(monkeypatch)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        assert milestone.calls[0]["effort"] == "max"

    async def test_duration_is_per_milestone(self, root, repos, monkeypatch):
        project = make_project(root, 1, 2)
        now = [100.0]

        def advance():
            now[0] += 1.234567

        monkeypatch.setattr(foreman, "time", SimpleNamespace(monotonic=lambda: now[0]))
        use_seams(monkeypatch, FakeMilestone(on_call=advance))

        await foreman.run_foreman(THREAD_ID, PROJECT)

        ends = [e for e in events(project) if e["event_type"] == "MILESTONE_END"]
        assert [e["duration_seconds"] for e in ends] == [1.23, 1.23]

    async def test_end_carries_only_the_body_discriminators(
        self, root, repos, monkeypatch
    ):
        project = make_project(root, 1)
        detail = {"phase": 2, "returncode": None, "timed_out": True}
        use_seams(monkeypatch, FakeMilestone(MilestoneStatus.TIMEOUT, detail=detail))

        await foreman.run_foreman(THREAD_ID, PROJECT)

        end = events(project)[-1]
        assert end["status"] == "timeout"
        assert detail.items() <= end.items()
        assert "reason" not in end


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [
            MilestoneStatus.PHASE1_FAILED,
            MilestoneStatus.PHASE2_FAILED,
            MilestoneStatus.TIMEOUT,
        ],
    )
    async def test_failure_stops_the_run(self, root, repos, monkeypatch, status):
        project = make_project(root, 1, 2)
        milestone, amend = use_seams(monkeypatch, FakeMilestone(status))

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert milestone.numbers == [1]
        assert not state_file(project).exists()
        assert amend.cursors_seen == []
        assert repos.instances[0].rows == {THREAD_ID: status.value}
        assert repos.instances[0].closed


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, root, repos, monkeypatch):
        project = make_project(root, 1, 2)
        milestone, amend = use_seams(
            monkeypatch, FakeMilestone(MilestoneStatus.PAUSED_USAGE_LIMIT)
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        assert milestone.numbers == [1]
        assert not state_file(project).exists()
        assert amend.cursors_seen == []
        assert repos.instances[0].rows == {THREAD_ID: "paused_usage_limit"}


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, root, repos, monkeypatch, caplog):
        make_project(root, 1, 2)
        milestone, _ = use_seams(monkeypatch, amend=FakeAmend(returncode=7))

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert milestone.numbers == [1, 2]
        assert (
            "commit amendment for milestone 2 exited 7 \N{EM DASH} continuing"
            in messages(caplog, logging.WARNING)
        )

    async def test_exception_warns_and_continues(
        self, root, repos, monkeypatch, caplog
    ):
        make_project(root, 1, 2)
        milestone, _ = use_seams(
            monkeypatch, amend=FakeAmend(error=RuntimeError("fail"))
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert milestone.numbers == [1, 2]
        assert (
            "commit amendment for milestone 2 raised RuntimeError('fail') "
            "\N{EM DASH} continuing" in messages(caplog, logging.WARNING)
        )

    async def test_cursor_written_before_amend(self, root, repos, monkeypatch):
        make_project(root, 1, 2)
        _, amend = use_seams(monkeypatch)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        assert amend.cursors_seen == [1, 2]


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(
        self, root, repos, monkeypatch, caplog
    ):
        project = make_project(root, 1, 2)
        milestone, amend = use_seams(
            monkeypatch, FakeMilestone(detail={"operator_review": "check spec"})
        )

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        assert milestone.numbers == [1]
        assert amend.cursors_seen == [1]
        assert read_state(project) == {
            "last_processed_milestone": 1,
            "operator_review": {"milestone": 1, "summary": "check spec"},
        }
        assert repos.instances[0].rows == {THREAD_ID: "complete"}
        assert messages(caplog, logging.ERROR) == [
            "===== FOREMAN PAUSED (operator review) \N{EM DASH} milestone 1 ===== "
            "check spec. Milestone 1 is committed and the cursor advanced; read "
            '.ai/RETROSPECTIVE.md \N{SECTION SIGN} "Operator Review Requested" for '
            "milestone 1, act, and re-run the Foreman to resume from milestone 2. ======"
        ]

    async def test_unacknowledged_review_is_not_cleared(
        self, root, repos, monkeypatch
    ):
        project = make_project(
            root, 1, state={"operator_review": {"milestone": 1, "summary": "s"}}
        )
        before = state_file(project).read_text()
        use_seams(monkeypatch, FakeMilestone(MilestoneStatus.PHASE1_FAILED))

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert state_file(project).read_text() == before

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, root, repos, monkeypatch, caplog, capsys
    ):
        caplog.set_level(logging.INFO)
        project = make_project(
            root,
            1,
            state={
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 1, "summary": "s"},
            },
        )
        use_seams(monkeypatch)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert read_state(project) == {"last_processed_milestone": 1}
        assert capsys.readouterr().out == EMPTY_SIGNAL
        assert (
            "Resuming past operator review requested at milestone 1"
            in messages(caplog, logging.INFO)
        )

    async def test_entry_without_a_summary_is_cleared(self, root, repos, monkeypatch):
        project = make_project(
            root,
            state={"last_processed_milestone": 3, "operator_review": {"milestone": 3}},
        )
        use_seams(monkeypatch)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        assert read_state(project) == {"last_processed_milestone": 3}


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(
        self, root, repos, monkeypatch
    ):
        project = make_project(
            root,
            1,
            2,
            state={
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 1, "summary": "s"},
            },
        )
        milestone, _ = use_seams(monkeypatch)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert milestone.numbers == [2]
        assert read_state(project) == {"last_processed_milestone": 2}


class TestRunForemanValidationAndPaths:
    async def test_invalid_thread_id(self, root, repos):
        with pytest.raises(ValueError):
            await foreman.run_foreman("not-a-uuid", PROJECT)

        assert repos.instances == []

    async def test_missing_project_directory(self, root, repos):
        with pytest.raises(FileNotFoundError) as caught:
            await foreman.run_foreman(THREAD_ID, PROJECT)

        assert str(caught.value) == (
            f"project directory not found: {root / 'data' / PROJECT}"
        )

    async def test_missing_milestones_directory(self, root, repos):
        (root / "data" / PROJECT).mkdir(parents=True)

        with pytest.raises(FileNotFoundError) as caught:
            await foreman.run_foreman(THREAD_ID, PROJECT)

        assert str(caught.value) == (
            "milestones directory not found: "
            f"{root / 'data' / PROJECT / '.ai' / 'milestones'}"
        )

    async def test_database_sits_at_framework_root(self, root, repos, monkeypatch):
        make_project(root, 1)
        use_seams(monkeypatch)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        assert [repo.requested_path for repo in repos.instances] == [
            str((root / "data" / "threads.db").absolute())
        ]
        assert repos.instances[0].closed

    async def test_repo_closed_when_milestone_raises(self, root, repos, monkeypatch):
        make_project(root, 1)

        async def explode(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(foreman, "_run_milestone", explode)

        with pytest.raises(RuntimeError, match="boom"):
            await foreman.run_foreman(THREAD_ID, PROJECT)

        assert repos.instances[0].closed

    async def test_upper_case_uuid_logs_to_the_canonical_file(
        self, root, repos, monkeypatch
    ):
        project = make_project(root, 1)
        use_seams(monkeypatch)
        raw = THREAD_ID.upper()
        assert raw != THREAD_ID

        await foreman.run_foreman(raw, PROJECT)

        assert [p.name for p in (project / ".claude").iterdir()] == [
            f"{THREAD_ID}.jsonl"
        ]
        assert [(e["event_type"], e["thread_id"]) for e in events(project)] == [
            ("MILESTONE_START", THREAD_ID),
            ("MILESTONE_END", THREAD_ID),
        ]

    async def test_upper_case_uuid_reads_the_seeded_row(
        self, root, repos, monkeypatch, caplog
    ):
        make_project(root, 1)
        use_seams(monkeypatch)
        repos.seeds = [THREAD_ID]
        raw = THREAD_ID.upper()
        assert raw != THREAD_ID

        assert await foreman.run_foreman(raw, PROJECT) == 0

        repo = repos.instances[0]
        assert repo.read_uuids == [THREAD_ID]
        assert repo.created == []
        assert repo.rows == {THREAD_ID: "complete"}
        assert not [m for m in messages(caplog, logging.WARNING) if "not found" in m]

    async def test_upper_case_uuid_reaches_the_seam_canonical(
        self, root, repos, monkeypatch
    ):
        make_project(root, 1)
        milestone, _ = use_seams(monkeypatch)
        raw = THREAD_ID.upper()
        assert raw != THREAD_ID

        await foreman.run_foreman(raw, PROJECT)

        assert milestone.calls[0]["thread_id"] == str(uuid.UUID(raw))

    async def test_start_and_end_payloads_are_flat(self, root, repos, monkeypatch):
        project = make_project(root, 7)
        use_seams(monkeypatch)

        await foreman.run_foreman(THREAD_ID, PROJECT)

        start, end = events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "complete"
        for entry in (start, end):
            assert entry["milestone_index"] == 7
            assert entry["milestone_name"] == "MILESTONE_7"
            assert "milestone_number" not in entry
            assert "payload" not in entry


class TestLazyExports:
    @pytest.mark.parametrize("name", ["run_foreman", "discover_milestones"])
    def test_new_exports_map_to_absolute_path(self, name):
        assert app.orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.foreman"
        assert getattr(app.orchestrator, name) is getattr(foreman, name)

    def test_no_prior_key_removed(self):
        assert PRIOR_LAZY_IMPORT_KEYS <= set(app.orchestrator._LAZY_IMPORTS)


# Direct tests of `_run_milestone`: the CLI and git are faked, the loop is not run.

SUBJECT = "feat: MILESTONE_3 - Example Title"
SENTINEL = "OPERATOR REVIEW REQUESTED:"
LIMIT_MESSAGE = "usage limit reached"
GREEN = (0, "ok", "")


class Body:
    """One `_run_milestone` call with its collaborators faked."""

    def __init__(self, tmp_path, monkeypatch, caplog):
        self.project = tmp_path / "target"
        milestones = self.project / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        self.spec = milestones / "MILESTONE_3.md"
        self.spec.write_text("### Milestone 3: Example Title\n")
        self.caplog = caplog
        caplog.set_level(logging.INFO)
        self.logger = logging.getLogger("tests.milestone_caller")
        self.detail: dict = {}

        self.cli = AsyncMock(side_effect=[GREEN, GREEN])
        self.intent = AsyncMock(return_value=0)
        self.commit = AsyncMock(return_value=(0, SUBJECT))
        self.gate = AsyncMock(return_value=(True, SUBJECT))
        self.phase1_prompt = MagicMock(wraps=foreman._build_phase1_prompt)
        self.phase2_prompt = MagicMock(wraps=foreman._build_phase2_prompt)
        self.order = MagicMock()
        for name in ("cli", "intent", "commit", "gate"):
            self.order.attach_mock(getattr(self, name), name)

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self.cli)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self.intent)
        monkeypatch.setattr(foreman, "_run_git_commit", self.commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self.gate)
        monkeypatch.setattr(foreman, "_build_phase1_prompt", self.phase1_prompt)
        monkeypatch.setattr(foreman, "_build_phase2_prompt", self.phase2_prompt)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(
                api_retry_max=0,
                api_retry_base_delay_seconds=0,
                usage_limit_wait_cap_minutes=0,
            ),
        )

    async def run(
        self,
        number=3,
        model="run-model",
        phase1_model=None,
        phase1_model_map=None,
        timeout=42,
        **efforts,
    ):
        return await foreman._run_milestone(
            number,
            self.spec,
            THREAD_ID,
            self.project,
            model,
            phase1_model,
            phase1_model_map,
            "box",
            timeout,
            self.logger,
            self.detail,
            **efforts,
        )

    def lines(self, level):
        """The messages at `level` on the caller's logger, and on no other."""
        return [
            record.getMessage()
            for record in self.caplog.records
            if record.levelno == level and record.name == self.logger.name
        ]

    def result_lines(self, phase, number=3):
        prefix = f"MILESTONE {number} Phase {phase} exit_code="
        return [line for line in self.lines(logging.INFO) if line.startswith(prefix)]

    def cli_kwargs(self, key):
        return [call.kwargs[key] for call in self.cli.call_args_list]


@pytest.fixture
def body(tmp_path, monkeypatch, caplog):
    return Body(tmp_path, monkeypatch, caplog)


def outcomes(phase, result):
    """CLI results in which `phase` ends with `result` and any earlier one is green."""
    return [GREEN] * (phase - 1) + [result]


class TestExtractOperatorReview:
    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            (f"  {SENTINEL} foo", "foo"),
            (f"done\n{SENTINEL} foo  \ntrailer", "foo"),
            (f"**{SENTINEL}**", None),
            (f"`{SENTINEL} foo`", None),
            (f"see {SENTINEL} foo", None),
            (f"{SENTINEL} first\n{SENTINEL} second", "second"),
            (f"{SENTINEL} " + "a" * 300 + "b" * 100, "a" * 300),
            (SENTINEL, "(no summary given)"),
            (f"{SENTINEL}   \nnext line", "(no summary given)"),
            ("", None),
            ("no sentinel here\n", None),
        ],
    )
    def test_extract_operator_review_cases(self, stdout, expected):
        assert foreman._extract_operator_review(stdout) == expected


class TestRunMilestoneFlow:
    async def test_clean_run_commits_and_completes(self, body):
        assert await body.run() == MilestoneStatus.COMPLETE

        assert body.detail == {}
        assert [call[0] for call in body.order.mock_calls] == [
            "cli",
            "intent",
            "cli",
            "commit",
            "gate",
        ]
        body.commit.assert_awaited_once_with(body.project, 3, body.spec, body.logger)
        body.gate.assert_awaited_once_with(body.project, 3)
        info = body.lines(logging.INFO)
        assert f"MILESTONE 3 committed: {SUBJECT}" in info
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {SUBJECT})" in info
        assert body.lines(logging.WARNING) == []
        assert body.lines(logging.ERROR) == []
        body.phase1_prompt.assert_called_once_with(3, body.spec)
        assert body.cli_kwargs("prompt")[0] == foreman._build_phase1_prompt(
            3, body.spec
        )
        assert body.cli_kwargs("timeout") == [42, 42]

    async def test_phase1_failure(self, body):
        body.cli.side_effect = [(3, "", "boom")]

        assert await body.run() == MilestoneStatus.PHASE1_FAILED

        assert body.detail == {"phase": 1, "returncode": 3}
        assert body.cli.await_count == 1
        body.commit.assert_not_awaited()
        assert body.lines(logging.ERROR) == [
            "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'"
        ]

    async def test_phase2_failure(self, body):
        body.cli.side_effect = [GREEN, (5, "", "bad")]

        assert await body.run() == MilestoneStatus.PHASE2_FAILED

        assert body.detail == {"phase": 2, "returncode": 5}
        body.commit.assert_not_awaited()
        body.gate.assert_not_awaited()
        assert body.lines(logging.ERROR) == [
            "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'"
        ]

    async def test_phase1_pause_detail_attribution(self, body):
        body.cli.side_effect = [(1, LIMIT_MESSAGE, "")]

        assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        assert body.detail == {
            "phase": 1,
            "returncode": 1,
            "reason": "usage_limit_pause",
        }
        assert body.cli.await_count == 1
        body.commit.assert_not_awaited()

    async def test_phase2_pause_detail_attribution(self, body):
        body.cli.side_effect = [GREEN, (1, LIMIT_MESSAGE, "")]

        assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        assert body.detail == {
            "phase": 2,
            "returncode": 1,
            "reason": "usage_limit_pause",
        }
        body.commit.assert_not_awaited()

    async def test_phase2_timeout_payload(self, body):
        body.cli.side_effect = [GREEN, asyncio.TimeoutError()]

        assert await body.run() == MilestoneStatus.TIMEOUT

        assert body.detail == {"phase": 2, "returncode": None, "timed_out": True}
        body.commit.assert_not_awaited()

    async def test_git_commit_failure_ends_milestone(self, body):
        body.commit.return_value = (1, SUBJECT)

        assert await body.run() == MilestoneStatus.PHASE2_FAILED

        assert body.detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": SUBJECT,
        }
        body.commit.assert_awaited_once()
        body.gate.assert_not_awaited()
        assert body.lines(logging.ERROR) == [
            "MILESTONE 3 commit FAILED with exit code 1 "
            f"(subject '{SUBJECT}'). Cursor not advanced."
        ]

    async def test_written_subject_absent_on_complete(self, body):
        assert await body.run() == MilestoneStatus.COMPLETE

        assert "written_subject" not in body.detail

    async def test_canonical_commit_gate_failure_detail(self, body):
        body.cli.side_effect = [GREEN, (0, f"{SENTINEL} look here", "")]
        body.gate.return_value = (False, "chore: something else")

        assert await body.run() == MilestoneStatus.PHASE2_FAILED

        assert body.detail.pop("operator_review") == "look here"
        assert body.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "chore: something else",
        }
        assert body.lines(logging.ERROR) == [
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: chore: something else\n"
            "Cursor not advanced."
        ]


class TestRunMilestoneOperatorReview:
    async def test_phase1_sentinel_is_ignored(self, body):
        body.cli.side_effect = [(0, f"{SENTINEL} early", ""), GREEN]

        assert await body.run() == MilestoneStatus.COMPLETE

        assert "operator_review" not in body.detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, body):
        body.cli.side_effect = [GREEN, (0, f"done\n{SENTINEL} check the seam", "")]

        assert await body.run() == MilestoneStatus.COMPLETE

        assert body.detail == {"operator_review": "check the seam"}
        body.commit.assert_awaited_once()
        body.gate.assert_awaited_once()
        assert body.lines(logging.WARNING) == [
            "MILESTONE 3 Phase 2 requested operator review: check the seam"
        ]

    async def test_review_survives_a_failed_commit(self, body):
        body.cli.side_effect = [GREEN, (0, f"{SENTINEL} check the seam", "")]
        body.commit.return_value = (1, SUBJECT)

        assert await body.run() == MilestoneStatus.PHASE2_FAILED

        assert body.detail["reason"] == "commit_failed"
        assert body.detail["operator_review"] == "check the seam"


class TestRunMilestoneDispatch:
    @pytest.mark.parametrize(
        ("efforts", "expected", "shown"),
        [
            ({"effort": "high", "phase1_effort": "medium"}, ["medium", "high"], "medium"),
            ({"effort": "low"}, ["low", "low"], "low"),
            ({}, [None, None], "default"),
        ],
    )
    async def test_effort_parameter_threading(self, body, efforts, expected, shown):
        await body.run(**efforts)

        assert body.cli_kwargs("effort") == expected
        assert (
            f"MILESTONE 3 Phase 1 model=run-model effort={shown}"
            in body.lines(logging.INFO)
        )

    async def test_dispatch_line_precedes_the_phase1_call(self, body):
        seen: list[str] = []

        async def time_out(**kwargs):
            seen.extend(body.lines(logging.INFO))
            raise asyncio.TimeoutError

        body.cli.side_effect = time_out

        assert await body.run() == MilestoneStatus.TIMEOUT

        line = "MILESTONE 3 Phase 1 model=run-model effort=default"
        assert seen == [line]
        assert line in body.lines(logging.INFO)

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            ({"phase1_model_map": {2: "sonnet"}}, "sonnet"),
            ({"phase1_model": "haiku"}, "haiku"),
            ({}, "run-model"),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(self, body, flags, expected):
        await body.run(number=2, **flags)

        assert (
            f"MILESTONE 2 Phase 1 model={expected} effort=default"
            in body.lines(logging.INFO)
        )
        assert body.cli_kwargs("model") == [expected, "run-model"]

    async def test_every_phase_pins_project_path_as_cwd(self, body):
        await body.run()

        assert body.cli.await_count == 2
        for call in body.cli.call_args_list:
            assert call.kwargs["project_path"] == str(body.project)
            assert isinstance(call.kwargs["project_path"], str)

    async def test_both_phases_receive_the_target_persona_path(self, body):
        await body.run()

        expected = str(
            Path(body.project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        )
        assert body.cli_kwargs("persona_file") == [expected, expected]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_each_phase_passes_its_own_number(self, body, caplog, phase):
        body.cli.side_effect = outcomes(phase, (1, LIMIT_MESSAGE, ""))

        await body.run(number=7)

        banners = [
            m for m in messages(caplog, logging.ERROR) if "FOREMAN PAUSED" in m
        ]
        assert len(banners) == 1
        assert f"milestone 7 Phase {phase} " in banners[0]

    async def test_no_phase3_executed(self, body):
        assert await body.run() == MilestoneStatus.COMPLETE

        assert body.cli.await_count == 2
        assert not [key for key in body.detail if key.startswith("phase_3")]

    async def test_no_session_log_written(self, body):
        def snapshot():
            return {
                path: path.read_bytes() if path.is_file() else None
                for path in body.project.rglob("*")
            }

        before = snapshot()

        assert await body.run() == MilestoneStatus.COMPLETE

        assert snapshot() == before
        assert not (body.project / ".ai" / "foreman_session.log").exists()


class TestRunMilestonePhase2Prompt:
    async def test_phase1_stdout_reaches_the_prompt(self, body):
        body.cli.side_effect = [(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), GREEN]

        await body.run()

        prompt = body.cli_kwargs("prompt")[1]
        assert "PHASE1-STDOUT-MARK" in prompt
        assert "PHASE1-STDERR-MARK" not in prompt
        number, path, stdout, _ = body.phase2_prompt.call_args.args
        assert (number, path, stdout) == (3, body.spec, "PHASE1-STDOUT-MARK")

    async def test_phase1_duration_reaches_the_prompt(self, body, monkeypatch):
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)

        async def slow_first_phase(**kwargs):
            if body.cli.await_count == 1:
                await asyncio.sleep(0.2)
            return GREEN

        body.cli.side_effect = slow_first_phase

        await body.run()

        prompt = body.cli_kwargs("prompt")[1]
        assert "NOTE: Phase 1 took" in prompt
        assert "Phase 1 completed in 0.0s" not in prompt


class TestRunMilestoneResultLines:
    @pytest.fixture
    def clock(self, body, monkeypatch):
        """Make each CLI call take the next of 7s and 2s on the module's clock."""
        now = [100.0]
        seconds = iter([7.0, 2.0])
        results = list(body.cli.side_effect)

        def set_results(*values):
            results[:] = values

        async def timed(**kwargs):
            now[0] += next(seconds)
            result = results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        body.cli.side_effect = timed
        monkeypatch.setattr(foreman, "time", SimpleNamespace(monotonic=lambda: now[0]))
        return set_results

    async def test_phase_exit_code_and_duration_lines(self, body):
        await body.run()

        for phase in (1, 2):
            [line] = body.result_lines(phase)
            assert re.fullmatch(
                rf"MILESTONE 3 Phase {phase} exit_code=0 duration=\d+\.\ds "
                r"stdout_tail='ok' stderr_tail=''",
                line,
            )

    async def test_each_phase_is_timed_on_its_own(self, body, clock):
        await body.run()

        assert " duration=7.0s " in body.result_lines(1)[0]
        assert " duration=2.0s " in body.result_lines(2)[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_still_logs_the_result(self, body, phase):
        body.cli.side_effect = outcomes(phase, (3, "out", "boom"))

        await body.run()

        [line] = body.result_lines(phase)
        assert line.startswith(f"MILESTONE 3 Phase {phase} exit_code=3 ")
        assert line.endswith("stdout_tail='out' stderr_tail='boom'")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_still_logs_the_result(self, body, phase):
        body.cli.side_effect = outcomes(phase, (1, LIMIT_MESSAGE, ""))

        assert await body.run() == MilestoneStatus.PAUSED_USAGE_LIMIT

        [line] = body.result_lines(phase)
        assert line.startswith(f"MILESTONE 3 Phase {phase} exit_code=1 ")
        assert f"stdout_tail={LIMIT_MESSAGE!r}" in line

    async def test_tails_are_bounded(self, body):
        stream = "x" * 400 + "y" * 500
        body.cli.side_effect = [(3, stream, stream)]

        await body.run()

        [line] = body.result_lines(1)
        tail = repr("y" * 500)
        assert line.endswith(f" stdout_tail={tail} stderr_tail={tail}")
        assert body.lines(logging.ERROR) == [
            f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={tail}"
        ]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, body, clock, phase):
        clock(*outcomes(phase, asyncio.TimeoutError()))

        assert await body.run() == MilestoneStatus.TIMEOUT

        elapsed = {1: "7.0", 2: "2.0"}[phase]
        assert body.lines(logging.ERROR) == [
            f"MILESTONE 3 Phase {phase} TIMEOUT after {elapsed}s (limit=42s)"
        ]
        assert body.detail == {"phase": phase, "returncode": None, "timed_out": True}
        assert body.result_lines(phase) == []
        assert not [
            record
            for record in body.caplog.records
            if f"Phase {phase} exit_code=" in record.getMessage()
        ]


class TestRunMilestoneIntentToAdd:
    async def test_runs_once_between_the_phases(self, body):
        await body.run()

        body.intent.assert_awaited_once_with(body.project, body.logger)
        assert [call[0] for call in body.order.mock_calls][:3] == [
            "cli",
            "intent",
            "cli",
        ]

    @pytest.mark.parametrize(
        "result",
        [(3, "", "boom"), (1, LIMIT_MESSAGE, ""), asyncio.TimeoutError()],
        ids=["failed", "paused", "timed_out"],
    )
    async def test_not_run_after_an_unclean_phase1(self, body, result):
        body.cli.side_effect = [result]

        await body.run()

        body.intent.assert_not_awaited()

    async def test_an_exception_is_logged_and_the_milestone_goes_on(self, body):
        body.intent.side_effect = RuntimeError("x")

        assert await body.run() == MilestoneStatus.COMPLETE

        assert body.cli.await_count == 2
        body.commit.assert_awaited_once()
        assert body.lines(logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') \N{EM DASH} continuing"
        ]

    async def test_cancellation_propagates(self, body):
        body.intent.side_effect = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await body.run()

        assert body.cli.await_count == 1
        body.commit.assert_not_awaited()


# The four signatures that other callers depend on: a mocked call cannot see a shape.


def test_invoke_with_recovery_signature():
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
    assert [parameter.kind for parameter in parameters.values()] == [
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        *[inspect.Parameter.KEYWORD_ONLY] * 7,
    ]
    assert "logger" not in parameters


def test_run_git_amend_signature():
    signature = inspect.signature(foreman._run_git_amend)

    assert list(signature.parameters) == ["project_path", "logger"]
    assert signature.return_annotation is int


def test_foreman_module_logger_identity():
    assert foreman.logger.name == foreman.__name__


def test_run_milestone_signature():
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
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is None


# Integration: `run_foreman` driving the real `_run_milestone`. Only the CLI, the
# recovery settings and the four git helpers are faked. A test that does not ask
# for `repos` gets the engine's own repository on a file under `tmp_path`.


class Loop:
    """The faked collaborators of one integrated run."""

    def __init__(self, root, monkeypatch):
        self.root = root
        self.monkeypatch = monkeypatch
        self.cli = AsyncMock(return_value=GREEN)
        self.intent = AsyncMock(return_value=0)
        self.commit = AsyncMock(return_value=(0, SUBJECT))
        self.gate = AsyncMock(return_value=(True, SUBJECT))
        self.amend = AsyncMock(return_value=0)

        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: root)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self.cli)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self.intent)
        monkeypatch.setattr(foreman, "_run_git_commit", self.commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self.gate)
        monkeypatch.setattr(foreman, "_run_git_amend", self.amend)
        self.configure(model="cfg-model", effort=None)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(
                api_retry_max=0,
                api_retry_base_delay_seconds=0,
                usage_limit_wait_cap_minutes=0,
            ),
        )

    def configure(self, *, model, effort):
        config = foreman.config_loader
        self.monkeypatch.setattr(config, "get_default_claude_model", lambda: model)
        self.monkeypatch.setattr(config, "get_default_claude_effort", lambda: effort)

    def spy_on_milestone(self):
        """Record what `_run_milestone` receives, then run the real one."""
        received: list[tuple[tuple, dict]] = []
        real = foreman._run_milestone

        async def spy(*args, **kwargs):
            received.append((args, kwargs))
            return await real(*args, **kwargs)

        self.monkeypatch.setattr(foreman, "_run_milestone", spy)
        return received

    def cli_kwargs(self, key):
        return [call.kwargs[key] for call in self.cli.call_args_list]


@pytest.fixture
def loop(tmp_path, monkeypatch):
    return Loop(tmp_path, monkeypatch)


async def read_row(root: Path, thread_uuid: str):
    """Read a thread over a connection of its own, after the run has closed its."""
    repo = foreman.persistence.ThreadRepository(
        db_path=str(root / "data" / "threads.db")
    )
    try:
        return await repo.read(thread_uuid)
    finally:
        await repo.close()


def stored_uuids(root: Path) -> list[str]:
    with closing(sqlite3.connect(root / "data" / "threads.db")) as connection:
        return [row[0] for row in connection.execute("SELECT uuid FROM threads")]


def last_end(project: Path) -> dict:
    return [e for e in events(project) if e["event_type"] == "MILESTONE_END"][-1]


class TestReadMissPersistence:
    async def test_read_miss_row_survives_the_run(self, loop):
        make_project(loop.root, 1)
        thread_uuid = str(uuid.uuid4())

        assert await foreman.run_foreman(thread_uuid, PROJECT) == 0

        assert await read_row(loop.root, thread_uuid) is not None

    async def test_upper_case_uuid_is_stored_once_in_canonical_form(
        self, loop, caplog
    ):
        make_project(loop.root, 1)
        raw = THREAD_ID.upper()
        assert raw != THREAD_ID

        assert await foreman.run_foreman(raw, PROJECT) == 0

        assert await read_row(loop.root, THREAD_ID) is not None
        assert stored_uuids(loop.root) == [THREAD_ID]
        assert [m for m in messages(caplog, logging.WARNING) if "not found in" in m]

        caplog.clear()
        assert await foreman.run_foreman(raw, PROJECT) == 0

        assert not [m for m in messages(caplog, logging.WARNING) if "not found in" in m]
        assert stored_uuids(loop.root) == [THREAD_ID]


class TestTimeoutPropagation:
    async def test_run_timeout_reaches_both_cli_calls(self, loop, repos):
        make_project(loop.root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT, timeout=999) == 0

        assert loop.cli_kwargs("timeout") == [999, 999]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, loop, repos):
        make_project(loop.root, 1)
        loop.configure(model="configured-model", effort=None)

        assert await foreman.run_foreman(THREAD_ID, PROJECT, model=None) == 0

        assert loop.cli_kwargs("model") == ["configured-model"] * 2


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, loop):
        project = make_project(loop.root, 1, 2)
        loop.cli.side_effect = [GREEN, GREEN, (9, "", "err")]

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        end = last_end(project)
        assert end["milestone_index"] == 2
        assert (end["status"], end["phase"], end["returncode"]) == (
            "phase1_failed",
            1,
            9,
        )
        assert (await read_row(loop.root, THREAD_ID)).status == "phase1_failed"


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, loop, repos):
        project = make_project(loop.root, 1)
        received = loop.spy_on_milestone()
        model_map = {1: "mapped"}

        result = await foreman.run_foreman(
            THREAD_ID,
            PROJECT,
            timeout=99,
            phase1_model="p1",
            phase1_model_map=model_map,
            phase1_effort="low",
        )

        assert result == 0
        [(args, kwargs)] = received
        assert args == (
            1,
            project / ".ai" / "milestones" / "MILESTONE_1.md",
            THREAD_ID,
            project,
            "cfg-model",
            "p1",
            model_map,
            f"{PROJECT}-delta-1",
            99,
            foreman.logger,
            {},
        )
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, loop, repos):
        project = make_project(loop.root, 4)
        received = loop.spy_on_milestone()
        loop.cli.side_effect = [(0, "", ""), (7, "", "bad")]

        result = await foreman.run_foreman(
            THREAD_ID,
            PROJECT,
            model="run-model",
            phase1_model="p1-model",
            effort="high",
            phase1_effort="low",
        )

        assert result == 1
        assert len(received) == 1
        start, end = events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert {
            "milestone_index": 4,
            "milestone_name": "MILESTONE_4",
            "container": f"{PROJECT}-delta-1",
            "model": "run-model",
            "phase1_model": "p1-model",
            "effort": "high",
            "phase1_effort": "low",
        }.items() <= start.items()
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert (end["status"], end["phase"], end["returncode"]) == (
            "phase2_failed",
            2,
            7,
        )
        assert isinstance(end["duration_seconds"], float)


class TestEffortResolutionThroughTheLoop:
    async def test_configured_effort_and_phase1_override(self, loop, repos):
        project = make_project(loop.root, 1)
        loop.configure(model="cfg-model", effort="xhigh")
        received = loop.spy_on_milestone()

        result = await foreman.run_foreman(THREAD_ID, PROJECT, phase1_effort="low")

        assert result == 0
        start = events(project)[0]
        assert (start["effort"], start["phase1_effort"]) == ("xhigh", "low")
        [(_, kwargs)] = received
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}
        assert loop.cli_kwargs("effort") == ["low", "xhigh"]

    async def test_start_carries_resolved_values(self, loop, repos):
        project = make_project(loop.root, 1)
        loop.configure(model="cfg-model", effort="xhigh")

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        start = events(project)[0]
        assert start["event_type"] == "MILESTONE_START"
        assert start["phase1_effort"] == "xhigh"
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == start["model"]


class TestOutcomesThroughTheLoop:
    async def test_phase2_usage_limit_pauses(self, loop, repos):
        project = make_project(loop.root, 1)
        loop.cli.side_effect = [GREEN, (1, LIMIT_MESSAGE, "")]

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 2

        end = last_end(project)
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1

    async def test_green_milestone_has_no_third_phase(self, loop, repos):
        project = make_project(loop.root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        assert loop.cli.await_count == 2
        end = last_end(project)
        assert end["status"] == "complete"
        assert not [key for key in end if key.startswith("phase_3")]
        assert read_state(project)["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure(self, loop, repos, caplog):
        project = make_project(loop.root, 1)
        loop.gate.return_value = (False, "chore: wrong commit")

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 1

        assert not state_file(project).exists()
        assert {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "expected_prefix": "feat: MILESTONE_1",
            "head_subject": "chore: wrong commit",
        }.items() <= last_end(project).items()
        [error] = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.ERROR and record.name == foreman.logger.name
        ]
        assert "PHASE 2 COMPLETION CHECK: FAILED" in error
        assert "Cursor not advanced." in error

    async def test_amend_receives_the_module_logger(self, loop, repos):
        project = make_project(loop.root, 1)

        assert await foreman.run_foreman(THREAD_ID, PROJECT) == 0

        loop.amend.assert_awaited_once_with(project, foreman.logger)
        assert loop.amend.await_args.args[1] is foreman.logger
