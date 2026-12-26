import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import sqlite3
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import app.core.persistence as persistence
import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import MilestoneStatus

# Hex letters, so the upper-case form differs from the canonical one.
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
THREAD_UPPER = THREAD.upper()
PROJECT = "proj"

# Copied from the file as it stood at this milestone's start.
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}


def _make_project(root: Path, numbers, name: str = PROJECT) -> Path:
    project_path = root / "data" / name
    milestones = project_path / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for n in numbers:
        (milestones / f"MILESTONE_{n}.md").write_text(f"# {n}\n", encoding="utf-8")
    return project_path


def _state_file(project_path: Path) -> Path:
    return project_path / ".ai" / "foreman_state.json"


def _events(project_path: Path, thread: str = THREAD) -> list[dict]:
    path = project_path / ".claude" / f"{thread}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class FakeRepo(persistence.ThreadRepository):
    """In-memory repository that records its path, closure and status writes."""

    instances: list = []
    seeds: list = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(db_path=":memory:")
        self.given_path = db_path
        self.closed = False
        self.statuses: list[str] = []
        self._seeded = False
        FakeRepo.instances.append(self)

    async def _get_connection(self):
        conn = await super()._get_connection()
        if not self._seeded:
            self._seeded = True
            for seed in FakeRepo.seeds:
                await self.create(uuid=seed)
        return conn

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self):
        self.closed = True
        await super().close()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "default-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    FakeRepo.instances = []
    FakeRepo.seeds = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", FakeRepo)
    return tmp_path


class Seams:
    """Fakes for the two later seams, recording every call."""

    def __init__(self, monkeypatch, outcomes=None, amend=None):
        self.outcomes = outcomes or {}
        self.milestone_calls: list[dict] = []
        self.amend_calls: list[Path] = []
        self.amend_fn = amend

        async def fake_run_milestone(
            milestone_number, milestone_path, thread_id, project_path, model, phase1_model,
            phase1_model_map, container_name, timeout, logger, detail, *,
            effort=None, phase1_effort=None,
        ):
            self.milestone_calls.append(
                dict(
                    n=milestone_number, path=milestone_path, thread_id=thread_id,
                    project_path=project_path, model=model, phase1_model=phase1_model,
                    phase1_model_map=phase1_model_map, container_name=container_name,
                    timeout=timeout, logger=logger, effort=effort, phase1_effort=phase1_effort,
                )
            )
            outcome = self.outcomes.get(milestone_number, MilestoneStatus.COMPLETE)
            if isinstance(outcome, tuple):
                outcome, extra = outcome
                detail.update(extra)
            return outcome

        async def fake_amend(project_path, logger):
            self.amend_calls.append(project_path)
            if self.amend_fn is not None:
                return self.amend_fn(project_path)
            return 0

        monkeypatch.setattr(foreman, "_run_milestone", fake_run_milestone)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)


# ---------------------------------------------------------------- enum


def test_milestone_status_members():
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert not hasattr(MilestoneStatus, "PHASE3_PENDING")
    assert not hasattr(MilestoneStatus, "RUNNING")


# ---------------------------------------------------------------- resolver


class TestResolveProjectRoot:
    def test_env_tier(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "fw"))
        assert foreman._resolve_project_root() == tmp_path / "fw"

    def test_empty_env_is_ignored(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == tmp_path

    def test_app_tier(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == Path("/app")
        assert Path.cwd() != Path("/app")

    def test_cwd_tier(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == tmp_path

    def test_app_root_exists_is_path_exists(self):
        assert foreman._app_root_exists() is Path("/app").exists()


# ---------------------------------------------------------------- discovery


class TestDiscoverMilestones:
    def test_exact_regex_with_decoys(self, tmp_path):
        mdir = tmp_path / "milestones"
        mdir.mkdir()
        for name in (
            "MILESTONE_3.md", "MILESTONE_3_old.md", "MILESTONE_3x.md",
            "MILESTONE_3.md.bak", "MILESTONE_PLAN_SD_03b.md",
        ):
            (mdir / name).write_text("x", encoding="utf-8")
        assert foreman.discover_milestones(mdir) == [(3, mdir / "MILESTONE_3.md")]

    def test_sorted_numerically_ascending(self, tmp_path):
        project = _make_project(tmp_path, [10, 2, 1])
        mdir = project / ".ai" / "milestones"
        result = foreman.discover_milestones(mdir)
        assert [n for n, _ in result] == [1, 2, 10]
        assert all(isinstance(p, Path) for _, p in result)

    def test_cursor_filters_completed(self, tmp_path):
        project = _make_project(tmp_path, [1, 2, 3])
        foreman._write_state(project, {"last_processed_milestone": 2})
        result = foreman.discover_milestones(project / ".ai" / "milestones", project_path=project)
        assert [n for n, _ in result] == [3]

    def test_missing_state_returns_all(self, tmp_path):
        project = _make_project(tmp_path, [1, 2])
        result = foreman.discover_milestones(project / ".ai" / "milestones", project_path=project)
        assert [n for n, _ in result] == [1, 2]

    def test_non_int_cursor_string_returns_all(self, tmp_path):
        project = _make_project(tmp_path, [1, 2])
        foreman._write_state(project, {"last_processed_milestone": "2"})
        result = foreman.discover_milestones(project / ".ai" / "milestones", project_path=project)
        assert [n for n, _ in result] == [1, 2]

    def test_without_project_path_cursor_is_ignored(self, tmp_path):
        project = _make_project(tmp_path, [1, 2])
        foreman._write_state(project, {"last_processed_milestone": 2})
        result = foreman.discover_milestones(project / ".ai" / "milestones")
        assert [n for n, _ in result] == [1, 2]


# ---------------------------------------------------------------- state file


class TestStateFileWrites:
    def test_write_creates_ai_dir_and_round_trips(self, tmp_path):
        foreman._write_state(tmp_path / "p", {"a": 1})
        assert foreman._read_state(tmp_path / "p") == {"a": 1}

    def test_a_failed_replace_leaves_the_previous_state_intact(self, monkeypatch, tmp_path):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})

        def boom(src, dst):
            raise OSError("replace failed")

        with monkeypatch.context() as m:
            m.setattr(foreman.os, "replace", boom)
            with pytest.raises(OSError):
                foreman._write_state(tmp_path, {"last_processed_milestone": 2})
        assert foreman._read_cursor(tmp_path) == 1

        foreman._write_state(tmp_path, {"last_processed_milestone": 3})
        assert foreman._read_cursor(tmp_path) == 3
        assert sorted(p.name for p in (tmp_path / ".ai").iterdir()) == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {"last_processed_milestone": True, "operator_review": {"milestone": True, "summary": "s"}},
        )
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_valid_cursor_and_review(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {"last_processed_milestone": 0, "operator_review": {"milestone": 4, "summary": "s"}},
        )
        assert foreman._read_cursor(tmp_path) == 0
        assert foreman._read_operator_review(tmp_path) == {"milestone": 4, "summary": "s"}

    def test_missing_state_reads_empty(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_non_dict_json_reads_empty(self, tmp_path):
        (tmp_path / ".ai").mkdir()
        _state_file(tmp_path).write_text("[1, 2]", encoding="utf-8")
        assert foreman._read_state(tmp_path) == {}

    def test_invalid_json_propagates(self, tmp_path):
        (tmp_path / ".ai").mkdir()
        _state_file(tmp_path).write_text("{not json", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(tmp_path)
        with pytest.raises(json.JSONDecodeError):
            foreman._read_cursor(tmp_path)


# ---------------------------------------------------------------- routing


class TestResolvePhase1Model:
    def test_map_entry_wins(self):
        assert foreman.resolve_phase1_model(3, "p1", {3: "mapped", "default": "d"}, "m") == "mapped"

    def test_map_default_next(self):
        assert foreman.resolve_phase1_model(3, "p1", {"default": "d"}, "m") == "d"

    def test_phase1_model_next(self):
        assert foreman.resolve_phase1_model(3, "p1", {4: "x"}, "m") == "p1"
        assert foreman.resolve_phase1_model(3, "p1", None, "m") == "p1"

    def test_model_last(self):
        assert foreman.resolve_phase1_model(3, None, None, "m") == "m"
        assert foreman.resolve_phase1_model(3, None, {}, None) is None

    def test_none_values_in_map_fall_through(self):
        assert foreman.resolve_phase1_model(3, "p1", {3: None, "default": "d"}, "m") == "d"
        assert foreman.resolve_phase1_model(3, "p1", {3: None, "default": None}, "m") == "p1"


def test_resolve_phase1_effort():
    assert foreman.resolve_phase1_effort("high", "low") == "high"
    assert foreman.resolve_phase1_effort(None, "low") == "low"
    assert foreman.resolve_phase1_effort(None, None) is None


# ---------------------------------------------------------------- run_foreman


async def test_empty_milestone_list_prints_signal_and_returns_zero(env, monkeypatch, capsys):
    _make_project(env, [])
    Seams(monkeypatch)
    assert await foreman.run_foreman(THREAD, PROJECT) == 0
    assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"


async def test_missing_directories_raise(env):
    with pytest.raises(FileNotFoundError, match="project directory not found"):
        await foreman.run_foreman(THREAD, "nope")
    (env / "data" / "bare").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="milestones directory not found"):
        await foreman.run_foreman(THREAD, "bare")


class TestRunForemanValidationAndPaths:
    async def test_database_sits_at_framework_root(self, env, monkeypatch):
        _make_project(env, [1])
        Seams(monkeypatch)
        assert await foreman.run_foreman(THREAD, PROJECT) == 0
        (repo,) = FakeRepo.instances
        assert repo.given_path == str((env / "data" / "threads.db").absolute())
        assert repo.closed

    async def test_repo_closed_when_milestone_raises(self, env, monkeypatch):
        _make_project(env, [1])

        async def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(foreman, "_run_milestone", boom)
        with pytest.raises(RuntimeError):
            await foreman.run_foreman(THREAD, PROJECT)
        (repo,) = FakeRepo.instances
        assert repo.closed

    async def test_events_land_in_the_thread_rows_uuid_file(self, env, monkeypatch):
        project = _make_project(env, [1])
        seams = Seams(monkeypatch)
        assert THREAD_UPPER != THREAD
        await foreman.run_foreman(THREAD_UPPER, PROJECT)
        assert (project / ".claude" / f"{THREAD}.jsonl").is_file()
        assert not (project / ".claude" / f"{THREAD_UPPER}.jsonl").exists()
        assert [e["thread_id"] for e in _events(project)] == [THREAD, THREAD]
        assert seams.milestone_calls[0]["thread_id"] == str(uuid.UUID(THREAD_UPPER)) == THREAD

    async def test_seeded_row_is_read_by_canonical_uuid(self, env, monkeypatch, caplog):
        _make_project(env, [1])
        Seams(monkeypatch)
        FakeRepo.seeds = [THREAD]
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD_UPPER, PROJECT) == 0
        assert not [r for r in caplog.records if "not found" in r.getMessage()]
        assert FakeRepo.instances[0].statuses == ["complete"]

    async def test_read_miss_seeds_a_row_with_warning(self, env, monkeypatch, caplog):
        _make_project(env, [1])
        Seams(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            await foreman.run_foreman(THREAD, PROJECT)
        (record,) = [r for r in caplog.records if "not found" in r.getMessage()]
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"thread {THREAD} not found in {env / 'data' / 'threads.db'} — seeding a new row "
            "(no Plan CLI seed for this UUID)"
        )
        # The update persisted: the row was INSERTed, not fabricated in memory.
        assert FakeRepo.instances[0].statuses == ["complete"]

    async def test_start_and_end_payloads_are_flat(self, env, monkeypatch):
        project = _make_project(env, [7])
        Seams(monkeypatch, outcomes={7: (MilestoneStatus.COMPLETE, {"phase": 2, "returncode": 0})})
        await foreman.run_foreman(
            THREAD, PROJECT, model="mm", phase1_model="p1", phase1_model_map={7: "mapped"},
            effort="high", phase1_effort="low", container_name="box",
        )
        start, end = _events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 7
        assert start["milestone_name"] == "MILESTONE_7"
        assert start["container"] == "box"
        assert start["model"] == "mm"
        assert start["phase1_model"] == "mapped"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["milestone_index"] == 7
        assert end["milestone_name"] == "MILESTONE_7"
        assert end["status"] == "complete"
        assert isinstance(end["duration_seconds"], float)
        assert end["phase"] == 2 and end["returncode"] == 0
        assert "milestone_number" not in end

    async def test_end_payload_carries_no_hardcoded_discriminators(self, env, monkeypatch):
        project = _make_project(env, [1])
        Seams(monkeypatch)
        await foreman.run_foreman(THREAD, PROJECT)
        _, end = _events(project)
        assert not {"phase", "returncode", "reason"} & set(end)

    async def test_defaults_resolved_once_and_seam_args(self, env, monkeypatch):
        _make_project(env, [1, 2])
        seams = Seams(monkeypatch)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "medium")
        await foreman.run_foreman(THREAD, PROJECT, timeout=9, phase1_effort="low")
        first = seams.milestone_calls[0]
        assert first["model"] == "default-model"
        assert first["effort"] == "medium"
        assert first["phase1_effort"] == "low"
        assert first["container_name"] == f"{PROJECT}-delta-1"
        assert first["timeout"] == 9
        assert first["logger"] is foreman.logger
        assert first["project_path"] == env / "data" / PROJECT

    async def test_duration_is_per_milestone(self, env, monkeypatch):
        project = _make_project(env, [1, 2])
        Seams(monkeypatch)
        ticks = iter([100.0, 100.5, 200.0, 200.25])
        monkeypatch.setattr(foreman, "time", types.SimpleNamespace(monotonic=lambda: next(ticks)))
        await foreman.run_foreman(THREAD, PROJECT)
        ends = [e for e in _events(project) if e["event_type"] == "MILESTONE_END"]
        assert [e["duration_seconds"] for e in ends] == [0.5, 0.25]


async def test_runs_all_milestones_in_order_and_advances_cursor(env, monkeypatch):
    project = _make_project(env, [2, 1, 3])
    seams = Seams(monkeypatch)
    assert await foreman.run_foreman(THREAD, PROJECT) == 0
    assert [c["n"] for c in seams.milestone_calls] == [1, 2, 3]
    assert len(seams.amend_calls) == 3
    assert foreman._read_cursor(project) == 3
    assert FakeRepo.instances[0].statuses == ["complete"] * 3


async def test_cursor_skips_processed_milestones(env, monkeypatch):
    project = _make_project(env, [1, 2, 3])
    foreman._write_state(project, {"last_processed_milestone": 2})
    seams = Seams(monkeypatch)
    assert await foreman.run_foreman(THREAD, PROJECT) == 0
    assert [c["n"] for c in seams.milestone_calls] == [3]


async def test_cursor_written_before_amend(env, monkeypatch):
    project = _make_project(env, [1, 2])
    seen: list[int] = []

    def amend(project_path):
        seen.append(json.loads(_state_file(project_path).read_text(encoding="utf-8"))["last_processed_milestone"])
        return 0

    Seams(monkeypatch, amend=amend)
    await foreman.run_foreman(THREAD, PROJECT)
    assert seen == [1, 2]


async def test_state_file_preserves_unrelated_keys(env, monkeypatch):
    project = _make_project(env, [1, 2, 3])
    foreman._write_state(project, {"custom_key": "preserved", "phase3_pending": 1})
    Seams(monkeypatch)
    assert await foreman.run_foreman(THREAD, PROJECT) == 0
    state = json.loads(_state_file(project).read_text(encoding="utf-8"))
    assert state["custom_key"] == "preserved"
    assert state["phase3_pending"] == 1
    assert state["last_processed_milestone"] == 3


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, env, monkeypatch, caplog):
        _make_project(env, [1, 2])
        seams = Seams(monkeypatch, amend=lambda p: 7)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD, PROJECT) == 0
        assert [c["n"] for c in seams.milestone_calls] == [1, 2]
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 exited 7 — continuing" in messages

    async def test_exception_warns_and_continues(self, env, monkeypatch, caplog):
        _make_project(env, [1, 2])

        def amend(p):
            raise RuntimeError("git broke")

        seams = Seams(monkeypatch, amend=amend)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD, PROJECT) == 0
        assert [c["n"] for c in seams.milestone_calls] == [1, 2]
        exc = RuntimeError("git broke")
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert f"commit amendment for milestone 2 raised {exc!r} — continuing" in messages


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_returns_one_and_freezes(self, env, monkeypatch, status):
        project = _make_project(env, [1, 2])
        seams = Seams(monkeypatch, outcomes={1: status})
        assert await foreman.run_foreman(THREAD, PROJECT) == 1
        assert [c["n"] for c in seams.milestone_calls] == [1]
        assert not _state_file(project).exists()
        assert seams.amend_calls == []
        assert FakeRepo.instances[0].statuses == [status.value]
        (_, end) = _events(project)
        assert end["status"] == status.value


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, env, monkeypatch):
        project = _make_project(env, [1, 2, 3])
        foreman._write_state(project, {"last_processed_milestone": 0})
        seams = Seams(monkeypatch, outcomes={1: MilestoneStatus.PAUSED_USAGE_LIMIT})
        assert await foreman.run_foreman(THREAD, PROJECT) == 2
        assert [c["n"] for c in seams.milestone_calls] == [1]
        assert seams.amend_calls == []
        assert foreman._read_cursor(project) == 0
        assert FakeRepo.instances[0].statuses == ["paused_usage_limit"]


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, env, monkeypatch, caplog):
        project = _make_project(env, [1, 2])
        seams = Seams(
            monkeypatch,
            outcomes={1: (MilestoneStatus.COMPLETE, {"operator_review": "look at X"})},
        )
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD, PROJECT) == 2
        assert [c["n"] for c in seams.milestone_calls] == [1]
        assert len(seams.amend_calls) == 1
        state = json.loads(_state_file(project).read_text(encoding="utf-8"))
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": "look at X"}
        assert FakeRepo.instances[0].statuses[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == (
            "===== FOREMAN PAUSED (operator review) — milestone 1 ===== look at X. "
            "Milestone 1 is committed and the cursor advanced; read .ai/RETROSPECTIVE.md § "
            "\"Operator Review Requested\" for milestone 1, act, and re-run the Foreman to resume "
            "from milestone 2. ======"
        )

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, env, monkeypatch, caplog, capsys
    ):
        project = _make_project(env, [1])
        foreman._write_state(
            project,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        seams = Seams(monkeypatch)
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD, PROJECT) == 0
        assert seams.milestone_calls == []
        state = json.loads(_state_file(project).read_text(encoding="utf-8"))
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 1
        assert "Resuming past operator review requested at milestone 1" in [
            r.getMessage() for r in caplog.records
        ]
        assert "No unprocessed milestones found. Exiting." in capsys.readouterr().out

    async def _run_failing(self, env, monkeypatch, milestone, state):
        project = _make_project(env, [milestone])
        foreman._write_state(project, state)
        before = _state_file(project).read_text(encoding="utf-8")
        Seams(monkeypatch, outcomes={milestone: MilestoneStatus.PHASE1_FAILED})
        assert await foreman.run_foreman(THREAD, PROJECT) == 1
        assert _state_file(project).read_text(encoding="utf-8") == before

    async def test_unacknowledged_review_is_not_cleared(self, env, monkeypatch):
        # No recorded cursor at all: only the `cursor is not None` check keeps the entry.
        await self._run_failing(
            env, monkeypatch, 1, {"operator_review": {"milestone": 1, "summary": "s"}}
        )

    async def test_review_above_cursor_is_not_cleared(self, env, monkeypatch):
        await self._run_failing(
            env, monkeypatch, 2,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 3, "summary": "s"}},
        )


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(self, env, monkeypatch, caplog):
        project = _make_project(env, [1, 2, 3])
        foreman._write_state(
            project,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        seams = Seams(monkeypatch)
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(THREAD, PROJECT) == 0
        assert [c["n"] for c in seams.milestone_calls] == [2, 3]
        state = json.loads(_state_file(project).read_text(encoding="utf-8"))
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 3
        assert "Resuming past operator review requested at milestone 1" in [
            r.getMessage() for r in caplog.records
        ]

# ---------------------------------------------------------------- _run_milestone / parser

RM_SUBJECT = "feat: MILESTONE_3 - Example Title"
RM_LIMIT_MESSAGE = "You have hit your usage limit."
RM_LOGGER_NAME = "custom.test.logger"


class RmHarness:
    """Faked CLI, git helpers and recovery config around a direct `_run_milestone` call."""

    def __init__(self, monkeypatch, tmp_path):
        self.project_path = tmp_path / "data" / "target"
        (self.project_path / ".ai" / "milestones").mkdir(parents=True)
        self.milestone_path = self.project_path / ".ai" / "milestones" / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n", encoding="utf-8")
        self.results: list = [(0, "ok", ""), (0, "ok", "")]
        self.cli_calls: list[dict] = []
        self.events: list[str] = []
        self.commit_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.intent_calls: list[tuple] = []
        self.commit_result = (0, RM_SUBJECT)
        self.gate_result = (True, RM_SUBJECT)
        self.intent_exc: Exception | None = None
        self.cli_delays: dict[int, float] = {}
        self.detail: dict = {}
        self.logger = logging.getLogger(RM_LOGGER_NAME)

        async def fake_cli(**kwargs):
            index = len(self.cli_calls)
            self.cli_calls.append(kwargs)
            self.events.append("cli")
            if index in self.cli_delays:
                await asyncio.sleep(self.cli_delays[index])
            result = self.results[index]
            if isinstance(result, BaseException):
                raise result
            return result

        async def fake_commit(project_path, milestone_number, milestone_path, logger):
            self.commit_calls.append((project_path, milestone_number, milestone_path))
            self.events.append("commit")
            return self.commit_result

        async def fake_gate(project_path, milestone_number):
            self.gate_calls.append((project_path, milestone_number))
            return self.gate_result

        async def fake_intent(project_path, logger):
            self.intent_calls.append((project_path, logger))
            self.events.append("intent")
            if self.intent_exc is not None:
                raise self.intent_exc
            return 0

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 0, 0),
        )

    async def run(self, *, number=3, model="run-model", phase1_model=None, phase1_model_map=None,
                  timeout=None, effort=None, phase1_effort=None, logger=None):
        self.detail = {}
        return await foreman._run_milestone(
            number, self.milestone_path, THREAD, self.project_path, model, phase1_model,
            phase1_model_map, None, timeout, logger or self.logger, self.detail,
            effort=effort, phase1_effort=phase1_effort,
        )

    def reset_calls(self):
        self.cli_calls.clear()
        self.events.clear()


@pytest.fixture
def rm(monkeypatch, tmp_path):
    return RmHarness(monkeypatch, tmp_path)


def _rm_messages(caplog, level=None, name=RM_LOGGER_NAME):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == name and (level is None or r.levelno == level)
    ]


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        extract = foreman._extract_operator_review
        assert extract("  OPERATOR REVIEW REQUESTED: foo") == "foo"
        assert extract("**OPERATOR REVIEW REQUESTED:**") is None
        assert extract("`OPERATOR REVIEW REQUESTED: foo`") is None
        assert (
            extract("OPERATOR REVIEW REQUESTED: first\nnoise\nOPERATOR REVIEW REQUESTED: second\n")
            == "second"
        )
        assert extract("OPERATOR REVIEW REQUESTED: " + "a" * 400) == "a" * 300
        assert extract("OPERATOR REVIEW REQUESTED:") == "(no summary given)"
        assert extract("OPERATOR REVIEW REQUESTED:   \n") == "(no summary given)"
        assert extract("nothing to see here") is None
        assert extract("") is None
        assert extract("operator review requested: foo") is None


class TestRunMilestoneFlow:
    async def test_phase1_pause_detail_attribution(self, rm):
        rm.results = [(1, RM_LIMIT_MESSAGE, "")]
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert rm.detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(rm.cli_calls) == 1

    async def test_phase2_pause_detail_attribution(self, rm):
        rm.results = [(0, "ok", ""), (1, RM_LIMIT_MESSAGE, "")]
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert rm.detail["phase"] == 2
        assert rm.detail["reason"] == "usage_limit_pause"
        assert rm.detail["returncode"] == 1
        assert "timed_out" not in rm.detail
        assert rm.commit_calls == []


async def test_phase1_sentinel_is_ignored(rm):
    rm.results = [(0, "OPERATOR REVIEW REQUESTED: nope", ""), (0, "ok", "")]
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert "operator_review" not in rm.detail


async def test_operator_review_is_extracted_and_the_commit_still_runs(rm, caplog):
    rm.results = [(0, "ok", ""), (0, "done\nOPERATOR REVIEW REQUESTED: look here\n", "")]
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.COMPLETE
    assert rm.detail["operator_review"] == "look here"
    assert len(rm.commit_calls) == 1 and len(rm.gate_calls) == 1
    assert "MILESTONE 3 Phase 2 requested operator review: look here" in _rm_messages(
        caplog, logging.WARNING
    )


async def test_operator_review_preserved_on_commit_failure(rm):
    rm.results = [(0, "ok", ""), (0, "OPERATOR REVIEW REQUESTED: keep me", "")]
    rm.commit_result = (1, RM_SUBJECT)
    assert await rm.run() is MilestoneStatus.PHASE2_FAILED
    assert rm.detail["reason"] == "commit_failed"
    assert rm.detail["operator_review"] == "keep me"


async def test_both_phases_receive_the_target_persona_path(rm):
    assert await rm.run() is MilestoneStatus.COMPLETE
    expected = str(Path(rm.project_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
    assert [c["persona_file"] for c in rm.cli_calls] == [expected, expected]


async def test_every_phase_pins_project_path_as_cwd(rm):
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert len(rm.cli_calls) == 2
    for call in rm.cli_calls:
        assert call["project_path"] == str(rm.project_path)
        assert isinstance(call["project_path"], str)


async def test_effort_parameter_threading(rm, caplog):
    with caplog.at_level(logging.INFO):
        await rm.run(effort="high", phase1_effort="medium")
    assert [c["effort"] for c in rm.cli_calls] == ["medium", "high"]
    assert "MILESTONE 3 Phase 1 model=run-model effort=medium" in _rm_messages(caplog)

    rm.reset_calls()
    await rm.run(effort="low")
    assert [c["effort"] for c in rm.cli_calls] == ["low", "low"]

    rm.reset_calls()
    await rm.run()
    assert [c["effort"] for c in rm.cli_calls] == [None, None]


async def test_dispatch_logged_before_phase1_call(rm, caplog):
    rm.results = [asyncio.TimeoutError()]
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.TIMEOUT
    assert "MILESTONE 3 Phase 1 model=run-model effort=default" in _rm_messages(
        caplog, logging.INFO
    )


async def test_dispatch_line_precedes_the_cli_call(rm):
    seen: list[str] = []

    class Spy(logging.Handler):
        def emit(self, record):
            seen.append(f"{record.getMessage()} |cli_calls={len(rm.cli_calls)}")

    handler = Spy(level=logging.INFO)
    rm.logger.addHandler(handler)
    previous_level = rm.logger.level
    rm.logger.setLevel(logging.INFO)
    try:
        await rm.run()
    finally:
        rm.logger.removeHandler(handler)
        rm.logger.setLevel(previous_level)
    assert seen[0] == "MILESTONE 3 Phase 1 model=run-model effort=default |cli_calls=0"


async def test_phase1_model_resolution_in_milestone(rm, caplog):
    with caplog.at_level(logging.INFO):
        await rm.run(number=2, phase1_model_map={2: "sonnet"})
    assert "MILESTONE 2 Phase 1 model=sonnet effort=default" in _rm_messages(caplog)
    assert [c["model"] for c in rm.cli_calls] == ["sonnet", "run-model"]

    rm.reset_calls()
    await rm.run(phase1_model="haiku")
    assert [c["model"] for c in rm.cli_calls] == ["haiku", "run-model"]

    rm.reset_calls()
    await rm.run()
    assert [c["model"] for c in rm.cli_calls] == ["run-model", "run-model"]


async def test_phase_exit_code_and_duration_lines(rm, caplog):
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.COMPLETE
    messages = _rm_messages(caplog, logging.INFO)
    for phase in (1, 2):
        pattern = (
            rf"MILESTONE 3 Phase {phase} exit_code=0 duration=\d+\.\ds "
            r"stdout_tail='ok' stderr_tail=''"
        )
        assert len([m for m in messages if re.fullmatch(pattern, m)]) == 1


@pytest.mark.parametrize("phase", [1, 2])
async def test_failing_exit_emits_result_line(rm, caplog, phase):
    rm.results = [(0, "ok", ""), (3, "out", "boom")] if phase == 2 else [(3, "out", "boom")]
    with caplog.at_level(logging.INFO):
        await rm.run()
    pattern = (
        rf"MILESTONE 3 Phase {phase} exit_code=3 duration=\d+\.\ds "
        r"stdout_tail='out' stderr_tail='boom'"
    )
    assert len([m for m in _rm_messages(caplog) if re.fullmatch(pattern, m)]) == 1


@pytest.mark.parametrize("phase", [1, 2])
async def test_usage_limit_pause_emits_result_line(rm, caplog, phase):
    limit = (1, RM_LIMIT_MESSAGE, "")
    rm.results = [(0, "ok", ""), limit] if phase == 2 else [limit]
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
    pattern = (
        rf"MILESTONE 3 Phase {phase} exit_code=1 duration=\d+\.\ds "
        rf"stdout_tail={re.escape(repr(RM_LIMIT_MESSAGE))} stderr_tail=''"
    )
    assert len([m for m in _rm_messages(caplog) if re.fullmatch(pattern, m)]) == 1


@pytest.mark.parametrize("phase", [1, 2])
async def test_timeout_line_records_the_limit(rm, caplog, phase):
    rm.results = [(0, "ok", ""), asyncio.TimeoutError()] if phase == 2 else [asyncio.TimeoutError()]
    with caplog.at_level(logging.INFO):
        assert await rm.run(timeout=7) is MilestoneStatus.TIMEOUT
    errors = _rm_messages(caplog, logging.ERROR)
    pattern = rf"MILESTONE 3 Phase {phase} TIMEOUT after \d+\.\ds \(limit=7s\)"
    assert len([m for m in errors if re.fullmatch(pattern, m)]) == 1
    # The timed-out phase emits no result line at all.
    assert not [m for m in _rm_messages(caplog) if f"Phase {phase} exit_code=" in m]
    assert rm.detail == {"phase": phase, "returncode": None, "timed_out": True}


async def test_phase1_failure(rm, caplog):
    rm.results = [(3, "", "boom")]
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.PHASE1_FAILED
    assert rm.detail == {"phase": 1, "returncode": 3}
    assert len(rm.cli_calls) == 1 and rm.commit_calls == []
    assert "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'" in _rm_messages(
        caplog, logging.ERROR
    )


async def test_phase2_failure(rm, caplog):
    rm.results = [(0, "ok", ""), (5, "", "bad")]
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
    assert rm.detail == {"phase": 2, "returncode": 5}
    assert rm.commit_calls == []
    assert "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'" in _rm_messages(
        caplog, logging.ERROR
    )


async def test_clean_run_commits_and_completes(rm, caplog):
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.COMPLETE
    assert rm.detail == {}
    assert rm.commit_calls == [(rm.project_path, 3, rm.milestone_path)]
    assert rm.gate_calls == [(rm.project_path, 3)]
    infos = _rm_messages(caplog, logging.INFO)
    assert f"MILESTONE 3 committed: {RM_SUBJECT}" in infos
    assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {RM_SUBJECT})" in infos


async def test_phase2_timeout_payload(rm):
    rm.results = [(0, "ok", ""), asyncio.TimeoutError()]
    assert await rm.run() is MilestoneStatus.TIMEOUT
    assert rm.detail == {"phase": 2, "returncode": None, "timed_out": True}
    assert rm.commit_calls == []


async def test_git_commit_failure_ends_milestone(rm, caplog):
    rm.commit_result = (1, "feat: MILESTONE_3 - Example Title")
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
    assert rm.detail == {
        "reason": "commit_failed",
        "phase": 2,
        "returncode": 1,
        "expected_subject": "feat: MILESTONE_3 - Example Title",
    }
    assert rm.gate_calls == []
    assert (
        "MILESTONE 3 commit FAILED with exit code 1 "
        "(subject 'feat: MILESTONE_3 - Example Title'). Cursor not advanced."
    ) in _rm_messages(caplog, logging.ERROR)


async def test_written_subject_absent_on_complete(rm):
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert "written_subject" not in rm.detail


async def test_canonical_commit_gate_failure_detail(rm, caplog):
    rm.results = [(0, "ok", ""), (0, "OPERATOR REVIEW REQUESTED: look here", "")]
    rm.gate_result = (False, "chore: unrelated")
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
    assert rm.detail.pop("operator_review") == "look here"
    assert rm.detail == {
        "phase": 2,
        "returncode": -1,
        "reason": "missing_canonical_commit",
        "written_subject": RM_SUBJECT,
        "expected_prefix": "feat: MILESTONE_3",
        "head_subject": "chore: unrelated",
    }
    assert (
        "PHASE 2 COMPLETION CHECK: FAILED\n"
        "  expected HEAD subject prefix: feat: MILESTONE_3\n"
        "  actual HEAD subject: chore: unrelated\n"
        "Cursor not advanced."
    ) in _rm_messages(caplog, logging.ERROR)


async def test_phase_log_tail_bounding(rm, caplog):
    rm.results = [(3, "", "x" * 400 + "y" * 500)]
    with caplog.at_level(logging.INFO):
        await rm.run()
    assert (
        f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}"
        in _rm_messages(caplog, logging.ERROR)
    )


async def test_logs_through_received_logger(rm, caplog):
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.COMPLETE
    assert _rm_messages(caplog)
    assert not [r for r in caplog.records if r.name == foreman.logger.name]


async def test_phase1_stdout_and_duration_reach_phase2_prompt(rm, monkeypatch):
    rm.results = [(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), (0, "ok", "")]
    await rm.run()
    prompt2 = rm.cli_calls[1]["prompt"]
    assert "PHASE1-STDOUT-MARK" in prompt2
    assert "PHASE1-STDERR-MARK" not in prompt2

    rm.reset_calls()
    rm.results = [(0, "ok", ""), (0, "ok", "")]
    rm.cli_delays = {0: 0.2}
    monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
    await rm.run()
    prompt2 = rm.cli_calls[1]["prompt"]
    assert "NOTE: Phase 1 took 0.2s" in prompt2
    assert "Phase 1 completed in 0.0s" not in prompt2


@pytest.mark.parametrize("outcome", ["failed", "timeout", "paused"])
async def test_intent_to_add_not_called_without_green_phase1(rm, outcome):
    rm.results = {
        "failed": [(3, "", "boom")],
        "timeout": [asyncio.TimeoutError()],
        "paused": [(1, RM_LIMIT_MESSAGE, "")],
    }[outcome]
    await rm.run()
    assert rm.intent_calls == []


async def test_intent_to_add_invocation(rm):
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert rm.intent_calls == [(rm.project_path, rm.logger)]
    assert rm.events == ["cli", "intent", "cli", "commit"]


async def test_intent_to_add_exception_is_non_fatal(rm, caplog):
    rm.intent_exc = RuntimeError("x")
    with caplog.at_level(logging.INFO):
        assert await rm.run() is MilestoneStatus.COMPLETE
    assert len(rm.cli_calls) == 2 and len(rm.commit_calls) == 1
    assert _rm_messages(caplog, logging.WARNING) == [
        "MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing"
    ]


async def test_no_phase3_executed(rm):
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert len(rm.cli_calls) == 2
    assert not [k for k in rm.detail if k.startswith("phase_3")]


async def test_no_session_log_file_created(rm):
    def snapshot():
        return sorted(str(p.relative_to(rm.project_path)) for p in rm.project_path.rglob("*"))

    before = snapshot()
    assert await rm.run() is MilestoneStatus.COMPLETE
    assert snapshot() == before
    assert not (rm.project_path / ".ai" / "foreman_session.log").exists()


# ---------------------------------------------------------------- exports


def test_module_logger_is_a_module_attribute():
    assert isinstance(foreman.logger, logging.Logger)


def test_lazy_exports_resolve_and_prior_keys_remain():
    assert orchestrator.run_foreman is foreman.run_foreman
    assert orchestrator.discover_milestones is foreman.discover_milestones
    assert orchestrator._LAZY_IMPORTS["run_foreman"] == "app.orchestrator.foreman"
    assert orchestrator._LAZY_IMPORTS["discover_milestones"] == "app.orchestrator.foreman"
    for name, module in PRIOR_LAZY_IMPORTS.items():
        assert orchestrator._LAZY_IMPORTS[name] == module


# ---------------------------------------------------------------- M27: loop-level tests
# These drive `run_foreman` with the REAL `_run_milestone`; only the CLI, the recovery config and
# the four git helpers are faked. The repository is the real file-backed one under `tmp_path`.

class LoopHarness:
    def __init__(self, monkeypatch, tmp_path):
        self.root = tmp_path
        self.db_path = tmp_path / "data" / "threads.db"
        self.results: list = []
        self.cli_calls: list[dict] = []
        self.amend_calls: list[tuple] = []
        self.milestone_calls: list[tuple] = []
        self.real_run_milestone = foreman._run_milestone

        async def fake_cli(**kwargs):
            index = len(self.cli_calls)
            self.cli_calls.append(kwargs)
            return self.results[index] if index < len(self.results) else (0, "ok", "")

        async def fake_commit(project_path, milestone_number, milestone_path, logger):
            return (0, f"feat: MILESTONE_{milestone_number}")

        async def fake_gate(project_path, milestone_number):
            return (True, f"feat: MILESTONE_{milestone_number}")

        async def fake_intent(project_path, logger):
            return 0

        async def fake_amend(project_path, logger):
            self.amend_calls.append((project_path, logger))
            return 0

        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 0, 0),
        )
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
        self.monkeypatch = monkeypatch

    def project(self, numbers) -> Path:
        return _make_project(self.root, numbers)

    def spy_on_run_milestone(self):
        """Record the seam's arguments, then await the REAL `_run_milestone` with them."""
        real = self.real_run_milestone

        async def spy(*args, **kwargs):
            self.milestone_calls.append((args, kwargs, dict(args[10])))
            return await real(*args, **kwargs)

        self.monkeypatch.setattr(foreman, "_run_milestone", spy)

    async def run(self, thread: str = THREAD, **kwargs) -> int:
        return await foreman.run_foreman(thread, PROJECT, **kwargs)

    async def read_thread(self, thread: str = THREAD):
        repo = persistence.ThreadRepository(db_path=str(self.db_path))
        try:
            return await repo.read(thread)
        finally:
            await repo.close()

    def row_count(self) -> int:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            return conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]


@pytest.fixture
def loop(monkeypatch, tmp_path):
    return LoopHarness(monkeypatch, tmp_path)


class TestSignatureDetectors:
    def test_invoke_with_recovery_signature(self):
        params = inspect.signature(foreman._invoke_with_recovery).parameters
        assert list(params) == [
            "prompt", "project_path", "milestone_number", "phase", "model", "timeout",
            "recovery", "effort",
        ]
        assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        for name in list(params)[1:]:
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert "logger" not in params

    def test_run_git_amend_signature(self):
        sig = inspect.signature(foreman._run_git_amend)
        assert list(sig.parameters) == ["project_path", "logger"]
        assert sig.return_annotation is int

    def test_module_logger_identity(self):
        assert foreman.logger.name == foreman.__name__

    def test_run_milestone_signature(self):
        params = inspect.signature(foreman._run_milestone).parameters
        assert list(params) == [
            "milestone_number", "milestone_path", "thread_id", "project_path", "model",
            "phase1_model", "phase1_model_map", "container_name", "timeout", "logger", "detail",
            "effort", "phase1_effort",
        ]
        for name in ("effort", "phase1_effort"):
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert params[name].default is None


class TestCrossConnectionPersistence:
    async def test_read_miss_row_is_visible_to_a_second_connection(self, loop):
        loop.project([1])
        assert await loop.run() == 0
        thread = await loop.read_thread()
        assert thread is not None
        assert thread.UUID == THREAD
        assert thread.status == "complete"

    async def test_upper_case_uuid_is_stored_canonical_and_not_duplicated(self, loop, caplog):
        loop.project([1])
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await loop.run(THREAD_UPPER) == 0
        first = [r.getMessage() for r in caplog.records if "not found" in r.getMessage()]
        assert len(first) == 1  # the read-miss warning does fire on the first run
        assert str(uuid.UUID(THREAD_UPPER)) == THREAD
        thread = await loop.read_thread(THREAD)
        assert thread is not None
        assert thread.UUID == THREAD
        assert loop.row_count() == 1

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await loop.run(THREAD_UPPER) == 0
        assert [r.getMessage() for r in caplog.records if "not found" in r.getMessage()] == []
        assert loop.row_count() == 1


class TestTimeoutPropagation:
    async def test_non_default_timeout_reaches_invoke_claude_cli(self, loop):
        loop.project([1])
        assert await loop.run(timeout=42) == 0
        assert len(loop.cli_calls) == 2
        assert [call["timeout"] for call in loop.cli_calls] == [42, 42]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "configured-model")
        loop.project([1])
        assert await loop.run(model=None) == 0
        assert [call["model"] for call in loop.cli_calls] == ["configured-model", "configured-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, loop):
        project = loop.project([1, 2])
        loop.results = [(0, "ok", ""), (0, "ok", ""), (9, "", "err")]
        assert await loop.run() == 1
        end = _events(project)[-1]
        assert end["event_type"] == "MILESTONE_END"
        payload = end
        assert payload["milestone_index"] == 2
        assert payload["status"] == "phase1_failed"
        assert payload["phase"] == 1
        assert payload["returncode"] == 9
        thread = await loop.read_thread()
        assert thread is not None
        assert thread.status == "phase1_failed"
        assert foreman._read_cursor(project) == 1


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, loop):
        project = loop.project([1])
        loop.spy_on_run_milestone()
        status = await loop.run(
            timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"}, phase1_effort="low"
        )
        assert status == 0
        ((args, kwargs, detail_at_call),) = loop.milestone_calls
        assert len(args) == 11
        assert args[0] == 1
        assert args[1] == project / ".ai" / "milestones" / "MILESTONE_1.md"
        assert args[2] == THREAD
        assert args[3] == project
        assert args[4] == "cfg-model"
        assert args[5] == "p1"
        assert args[6] == {1: "mapped"}
        assert args[7] == f"{PROJECT}-delta-1"
        assert args[8] == 99
        assert args[9] is foreman.logger
        assert isinstance(args[10], dict) and detail_at_call == {}
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, loop):
        project = loop.project([4])
        loop.spy_on_run_milestone()
        loop.results = [(0, "", ""), (7, "", "bad")]
        assert await loop.run(container_name="my-box", model="m", phase1_model="p1") == 1
        events = _events(project)
        assert len(events) == 2
        start, end = events
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "my-box"
        assert start["model"] == "m"
        assert start["phase1_model"] == "p1"
        assert {"effort", "phase1_effort"} <= set(start)
        assert "milestone_number" not in start
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)
        assert len(loop.milestone_calls) == 1  # the real body ran behind the spy


class TestEffortThroughLoop:
    async def test_configured_effort_is_resolved_and_threaded(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        project = loop.project([1])
        loop.spy_on_run_milestone()
        assert await loop.run(phase1_effort="low") == 0
        start = _events(project)[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        ((_args, kwargs, _detail),) = loop.milestone_calls
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}
        assert [call["effort"] for call in loop.cli_calls] == ["low", "xhigh"]

    async def test_start_payload_carries_resolved_values_not_raw_none(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        project = loop.project([1])
        assert await loop.run(model="run-model") == 0
        start = _events(project)[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "run-model"
        assert start["model"] == "run-model"


class TestPauseAndGreenThroughLoop:
    async def test_phase2_usage_limit_pause(self, loop):
        project = loop.project([1])
        loop.results = [(0, "ok", ""), (1, RM_LIMIT_MESSAGE, "")]
        assert await loop.run() == 2
        end = _events(project)[-1]
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert not _state_file(project).exists()
        thread = await loop.read_thread()
        assert thread is not None and thread.status == "paused_usage_limit"

    async def test_green_run(self, loop):
        project = loop.project([1])
        assert await loop.run() == 0
        assert len(loop.cli_calls) == 2
        end = _events(project)[-1]
        assert end["status"] == "complete"
        assert not [key for key in end if key.startswith("phase_3")]
        assert foreman._read_cursor(project) == 1


class TestGateFailureThroughLoop:
    async def test_step_15a_gate_failure(self, loop, monkeypatch, caplog):
        project = loop.project([1])
        gate = AsyncMock(return_value=(False, "chore: bad commit"))
        monkeypatch.setattr(foreman, "_verify_canonical_commit", gate)
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            assert await loop.run() == 1
        gate.assert_awaited_once()
        assert not _state_file(project).exists()
        assert loop.amend_calls == []
        end = _events(project)[-1]
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "chore: bad commit"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            "PHASE 2 COMPLETION CHECK: FAILED" in m and "Cursor not advanced." in m for m in errors
        )


class TestAmendLoggerBinding:
    async def test_completed_milestone_amends_once_with_the_module_logger(self, loop):
        project = loop.project([1])
        assert await loop.run() == 0
        assert len(loop.amend_calls) == 1
        amended_path, amend_logger = loop.amend_calls[0]
        assert amended_path == project
        assert amend_logger is foreman.logger
