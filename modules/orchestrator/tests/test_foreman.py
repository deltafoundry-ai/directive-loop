"""Unit tests for the Foreman engine core (M22): scaffold, discovery, state, loop with faked seams."""
import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path

import pytest

import app.core.persistence as persistence
import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    MilestoneStatus,
    discover_milestones,
    resolve_phase1_effort,
    resolve_phase1_model,
    run_foreman,
)

# Hex-letter UUID: its upper-case form differs from it, so raw vs canonical is distinguishable.
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROJECT = "proj"

# Prior export entries, copied from __init__.py as it stood at M22 start.
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}


_BaseRepo = persistence.ThreadRepository


class FakeRepo(_BaseRepo):
    """ThreadRepository over ':memory:' that records its db_path, closure and status writes."""

    instances: list = []
    seed_uuids: list = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(":memory:")
        self.requested_db_path = db_path
        self.closed = False
        self.statuses: list[str] = []
        self.creates: list[str | None] = []
        self._seeded = False
        FakeRepo.instances.append(self)

    async def _get_connection(self):
        conn = await super()._get_connection()
        if not self._seeded:
            self._seeded = True
            for seed in FakeRepo.seed_uuids:
                await _BaseRepo.create(self, uuid=seed)
        return conn

    async def create(self, uuid=None):
        self.creates.append(uuid)
        return await super().create(uuid=uuid)

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self):
        self.closed = True
        await super().close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A framework root with one project, a fake repo, and config defaults."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    FakeRepo.instances = []
    FakeRepo.seed_uuids = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", FakeRepo)
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    project = tmp_path / "data" / PROJECT
    (project / ".ai" / "milestones").mkdir(parents=True)
    return tmp_path


def project_of(root: Path) -> Path:
    return root / "data" / PROJECT


def make_milestones(root: Path, *numbers: int) -> None:
    for n in numbers:
        (project_of(root) / ".ai" / "milestones" / f"MILESTONE_{n}.md").write_text("x")


def state_of(root: Path) -> dict:
    return json.loads((project_of(root) / ".ai" / "foreman_state.json").read_text())


def events_of(root: Path, thread: str = THREAD) -> list[dict]:
    path = project_of(root) / ".claude" / f"{thread}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


class Seams:
    """Fakes for both seams; records calls."""

    def __init__(self, monkeypatch, plan=None, amend=None):
        self.plan = plan or {}
        self.run_calls: list[tuple] = []
        self.amend_calls: list[int] = []
        self.amend_impl = amend
        monkeypatch.setattr(foreman, "_run_milestone", self._run)
        monkeypatch.setattr(foreman, "_run_git_amend", self._amend)

    async def _run(self, number, path, thread_id, project_path, model, p1m, p1map, container,
                   timeout, logger, detail, *, effort=None, phase1_effort=None):
        self.run_calls.append((number, thread_id, logger, effort, phase1_effort, container, timeout))
        status, extra = self.plan.get(number, (MilestoneStatus.COMPLETE, {}))
        if isinstance(status, Exception):
            raise status
        detail.update(extra)
        return status

    async def _amend(self, project_path, logger):
        self.amend_calls.append(1)
        if self.amend_impl is not None:
            return self.amend_impl(project_path, len(self.amend_calls))
        return 0

    @property
    def ran(self) -> list[int]:
        return [c[0] for c in self.run_calls]


class TestResolveProjectRoot:
    def test_env_var_precedence(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == tmp_path

    def test_empty_env_is_ignored(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert foreman._resolve_project_root() == Path.cwd() == tmp_path.resolve()

    def test_app_container_tier(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert foreman._resolve_project_root() == Path.cwd()
        assert foreman._resolve_project_root() == tmp_path.resolve()


class TestMilestoneStatus:
    def test_milestone_status_members(self):
        assert {m.name: m.value for m in MilestoneStatus} == {
            "COMPLETE": "complete",
            "PHASE1_FAILED": "phase1_failed",
            "PHASE2_FAILED": "phase2_failed",
            "TIMEOUT": "timeout",
            "PAUSED_USAGE_LIMIT": "paused_usage_limit",
        }
        assert len(MilestoneStatus) == 5
        assert MilestoneStatus.TIMEOUT == "timeout"
        assert not hasattr(MilestoneStatus, "PHASE3_PENDING")


class TestStateFileWrites:
    def test_a_failed_replace_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})
        before = (tmp_path / ".ai" / "foreman_state.json").read_text()

        def boom(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr(foreman.os, "replace", boom)
        with pytest.raises(OSError):
            foreman._write_state(tmp_path, {"last_processed_milestone": 2})
        assert (tmp_path / ".ai" / "foreman_state.json").read_text() == before
        assert foreman._read_cursor(tmp_path) == 1

        monkeypatch.undo()
        foreman._write_state(tmp_path, {"last_processed_milestone": 3})
        assert foreman._read_cursor(tmp_path) == 3
        assert sorted(p.name for p in (tmp_path / ".ai").iterdir()) == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {"last_processed_milestone": True, "operator_review": {"milestone": True, "summary": "x"}},
        )
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_corrupt_state_file_propagates_json_decode_error(self, tmp_path):
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("{not json")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(tmp_path)
        with pytest.raises(json.JSONDecodeError):
            foreman._read_cursor(tmp_path)

    def test_missing_and_non_dict_state(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("[1, 2]")
        assert foreman._read_state(tmp_path) == {}

    def test_review_summary_is_not_checked(self, tmp_path):
        foreman._write_state(tmp_path, {"operator_review": {"milestone": 3}})
        assert foreman._read_operator_review(tmp_path) == {"milestone": 3}
        foreman._write_state(tmp_path, {"operator_review": "nope"})
        assert foreman._read_operator_review(tmp_path) is None

    async def test_state_file_preserves_unrelated_keys(self, env, monkeypatch):
        make_milestones(env, 1, 2, 3)
        foreman._write_state(project_of(env), {"custom_key": "preserved", "phase3_pending": 1})
        Seams(monkeypatch)
        assert await run_foreman(THREAD, PROJECT) == 0
        state = state_of(env)
        assert state["custom_key"] == "preserved"
        assert state["phase3_pending"] == 1
        assert state["last_processed_milestone"] == 3


class TestDiscoverMilestones:
    def test_regex_matching_and_decoys(self, tmp_path):
        for name in [
            "MILESTONE_3.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
            "MILESTONE_4.md\n",
        ]:
            (tmp_path / name).write_text("x")
        assert discover_milestones(tmp_path) == [(3, tmp_path / "MILESTONE_3.md")]

    def test_sorted_numerically(self, tmp_path):
        for n in (10, 2, 1):
            (tmp_path / f"MILESTONE_{n}.md").write_text("x")
        assert [n for n, _ in discover_milestones(tmp_path)] == [1, 2, 10]

    def test_cursor_filtering(self, tmp_path):
        milestones = tmp_path / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        for n in (1, 2, 3):
            (milestones / f"MILESTONE_{n}.md").write_text("x")
        foreman._write_state(tmp_path, {"last_processed_milestone": 2})
        assert discover_milestones(milestones, project_path=tmp_path) == [(3, milestones / "MILESTONE_3.md")]
        assert [n for n, _ in discover_milestones(milestones)] == [1, 2, 3]

    def test_string_cursor_ignored(self, tmp_path):
        milestones = tmp_path / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        for n in (1, 2, 3):
            (milestones / f"MILESTONE_{n}.md").write_text("x")
        foreman._write_state(tmp_path, {"last_processed_milestone": "2"})
        assert [n for n, _ in discover_milestones(milestones, project_path=tmp_path)] == [1, 2, 3]

    def test_return_shape(self, tmp_path):
        (tmp_path / "MILESTONE_1.md").write_text("x")
        result = discover_milestones(tmp_path)
        assert isinstance(result, list)
        assert all(isinstance(t, tuple) and len(t) == 2 for t in result)
        assert isinstance(result[0][0], int) and isinstance(result[0][1], Path)


class TestModelAndEffortResolution:
    def test_resolve_phase1_model_precedence(self):
        m = {5: "five", "default": "dflt"}
        assert resolve_phase1_model(5, "p1", m, "m") == "five"
        assert resolve_phase1_model(6, "p1", m, "m") == "dflt"
        assert resolve_phase1_model(6, "p1", {}, "m") == "p1"
        assert resolve_phase1_model(6, "p1", None, "m") == "p1"
        assert resolve_phase1_model(6, None, None, "m") == "m"
        assert resolve_phase1_model(5, None, {5: None, "default": None}, "m") == "m"
        assert resolve_phase1_model(5, None, {5: None, "default": "dflt"}, "m") == "dflt"
        assert resolve_phase1_model(5, None, {"5": "str-key"}, "m") == "m"

    def test_resolve_phase1_effort(self):
        assert resolve_phase1_effort("medium", "high") == "medium"
        assert resolve_phase1_effort(None, "high") == "high"
        assert resolve_phase1_effort(None, None) is None


class TestRunForemanValidationAndPaths:
    async def test_missing_project_directory_raises(self, env, monkeypatch):
        Seams(monkeypatch)
        with pytest.raises(FileNotFoundError, match="project directory not found"):
            await run_foreman(THREAD, "nonexistent")

    async def test_missing_milestones_directory_raises(self, env, monkeypatch):
        Seams(monkeypatch)
        (env / "data" / "bare").mkdir()
        with pytest.raises(FileNotFoundError, match="milestones directory not found"):
            await run_foreman(THREAD, "bare")

    async def test_empty_milestone_list_exits_zero(self, env, monkeypatch, capsys):
        seams = Seams(monkeypatch)
        assert await run_foreman(THREAD, PROJECT) == 0
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert seams.run_calls == []

    async def test_database_sits_at_framework_root(self, env, monkeypatch):
        make_milestones(env, 1)
        Seams(monkeypatch)
        assert await run_foreman(THREAD, PROJECT) == 0
        (repo,) = FakeRepo.instances
        assert repo.requested_db_path == str((env / "data" / "threads.db").absolute())
        assert repo.closed is True

    async def test_repo_closed_when_milestone_raises(self, env, monkeypatch):
        make_milestones(env, 1)
        Seams(monkeypatch, plan={1: (RuntimeError("boom"), {})})
        with pytest.raises(RuntimeError, match="boom"):
            await run_foreman(THREAD, PROJECT)
        (repo,) = FakeRepo.instances
        assert repo.closed is True

    async def test_repo_closed_when_empty(self, env, monkeypatch):
        Seams(monkeypatch)
        await run_foreman(THREAD, PROJECT)
        assert FakeRepo.instances[0].closed is True

    async def test_canonical_uuid_handling(self, env, monkeypatch):
        upper = THREAD.upper()
        assert upper != THREAD
        make_milestones(env, 1)
        seams = Seams(monkeypatch)
        assert await run_foreman(upper, PROJECT) == 0
        assert seams.run_calls[0][1] == str(uuid.UUID(upper)) == THREAD
        assert (project_of(env) / ".claude" / f"{THREAD}.jsonl").is_file()
        assert not (project_of(env) / ".claude" / f"{upper}.jsonl").exists()
        assert [e["thread_id"] for e in events_of(env)] == [THREAD, THREAD]

    async def test_existing_row_read_by_canonical_uuid(self, env, monkeypatch, caplog):
        FakeRepo.seed_uuids = [THREAD]
        make_milestones(env, 1)
        Seams(monkeypatch)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(THREAD.upper(), PROJECT) == 0
        assert "not found" not in caplog.text
        (repo,) = FakeRepo.instances
        assert repo.creates == []
        assert repo.statuses == ["complete"]

    async def test_read_miss_seeds_row_with_canonical_uuid(self, env, monkeypatch, caplog):
        make_milestones(env, 1)
        Seams(monkeypatch)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(THREAD.upper(), PROJECT) == 0
        assert f"thread {THREAD} not found in" in caplog.text
        assert FakeRepo.instances[0].creates == [THREAD]

    async def test_start_and_end_payloads_are_flat(self, env, monkeypatch):
        make_milestones(env, 7)
        Seams(monkeypatch)
        assert await run_foreman(THREAD, PROJECT) == 0
        start, end = events_of(env)
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        for ev in (start, end):
            assert ev["milestone_index"] == 7
            assert ev["milestone_name"] == "MILESTONE_7"
            assert "milestone_number" not in ev
        assert end["status"] == "complete"
        assert isinstance(end["duration_seconds"], float)
        assert "phase" not in end and "returncode" not in end

    async def test_start_payload_model_and_effort(self, env, monkeypatch):
        make_milestones(env, 4)
        Seams(monkeypatch)
        await run_foreman(THREAD, PROJECT, phase1_model_map={4: "m4"}, effort="high", phase1_effort="low")
        start = events_of(env)[0]
        assert start["container"] == f"{PROJECT}-delta-1"
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == "m4"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"

    async def test_container_and_effort_defaults(self, env, monkeypatch):
        make_milestones(env, 1)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "medium")
        seams = Seams(monkeypatch)
        await run_foreman(THREAD, PROJECT, container_name="", timeout=9)
        _, _, logger, effort, p1_effort, container, timeout = seams.run_calls[0]
        assert container == ""
        assert effort == "medium"
        assert p1_effort is None
        assert timeout == 9
        assert logger is foreman.logger

    async def test_none_effort_survives(self, env, monkeypatch):
        make_milestones(env, 1)
        seams = Seams(monkeypatch)
        await run_foreman(THREAD, PROJECT)
        assert seams.run_calls[0][3] is None
        assert events_of(env)[0]["effort"] is None

    async def test_detail_is_fresh_per_milestone_and_spread_into_end(self, env, monkeypatch):
        make_milestones(env, 1, 2)
        Seams(monkeypatch, plan={1: (MilestoneStatus.COMPLETE, {"note": "a"})})
        await run_foreman(THREAD, PROJECT)
        ends = [e for e in events_of(env) if e["event_type"] == "MILESTONE_END"]
        assert ends[0]["note"] == "a"
        assert "note" not in ends[1]


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_stops_loop(self, env, monkeypatch, status):
        make_milestones(env, 1, 2)
        seams = Seams(monkeypatch, plan={1: (status, {"phase": 1, "returncode": 3})})
        assert await run_foreman(THREAD, PROJECT) == 1
        assert seams.ran == [1]
        assert seams.amend_calls == []
        assert not (project_of(env) / ".ai" / "foreman_state.json").exists()
        assert FakeRepo.instances[0].statuses == [status.value]
        end = events_of(env)[-1]
        assert end["status"] == status.value
        assert end["phase"] == 1 and end["returncode"] == 3


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, env, monkeypatch):
        make_milestones(env, 1, 2)
        seams = Seams(monkeypatch, plan={1: (MilestoneStatus.PAUSED_USAGE_LIMIT, {})})
        assert await run_foreman(THREAD, PROJECT) == 2
        assert seams.ran == [1]
        assert seams.amend_calls == []
        assert not (project_of(env) / ".ai" / "foreman_state.json").exists()
        assert FakeRepo.instances[0].statuses == ["paused_usage_limit"]


class TestOperatorReview:
    BANNER = (
        "===== FOREMAN PAUSED (operator review) — milestone 1 ===== Review needed. "
        "Milestone 1 is committed and the cursor advanced; read .ai/RETROSPECTIVE.md "
        "§ \"Operator Review Requested\" for milestone 1, act, and re-run the Foreman "
        "to resume from milestone 2. ======"
    )

    async def test_operator_review_pause_at_complete(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)
        seams = Seams(monkeypatch, plan={1: (MilestoneStatus.COMPLETE, {"operator_review": "Review needed"})})
        with caplog.at_level(logging.INFO):
            assert await run_foreman(THREAD, PROJECT) == 2
        assert seams.ran == [1]
        assert seams.amend_calls == [1]
        state = state_of(env)
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": "Review needed"}
        assert FakeRepo.instances[0].statuses[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == self.BANNER
        assert errors[0].name == foreman.logger.name

    async def test_unacknowledged_review_is_not_cleared(self, env, monkeypatch):
        make_milestones(env, 1)
        foreman._write_state(project_of(env), {"operator_review": {"milestone": 1, "summary": "s"}})
        before = (project_of(env) / ".ai" / "foreman_state.json").read_text()
        Seams(monkeypatch, plan={1: (MilestoneStatus.PHASE1_FAILED, {})})
        assert await run_foreman(THREAD, PROJECT) == 1
        assert (project_of(env) / ".ai" / "foreman_state.json").read_text() == before

    async def test_operator_review_acknowledged_resume(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)
        foreman._write_state(
            project_of(env),
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        seams = Seams(monkeypatch)
        with caplog.at_level(logging.INFO):
            assert await run_foreman(THREAD, PROJECT) == 0
        assert "Resuming past operator review requested at milestone 1" in caplog.text
        assert seams.ran == [2]
        state = state_of(env)
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 2

    async def test_review_without_summary_is_cleared_on_resume(self, env, monkeypatch):
        make_milestones(env, 4)
        foreman._write_state(
            project_of(env), {"last_processed_milestone": 3, "operator_review": {"milestone": 3}}
        )
        Seams(monkeypatch)
        await run_foreman(THREAD, PROJECT)
        assert "operator_review" not in state_of(env)

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, env, monkeypatch, caplog, capsys
    ):
        make_milestones(env, 1, 2)
        foreman._write_state(
            project_of(env),
            {"last_processed_milestone": 2, "operator_review": {"milestone": 2, "summary": "s"}},
        )
        seams = Seams(monkeypatch)
        with caplog.at_level(logging.INFO):
            assert await run_foreman(THREAD, PROJECT) == 0
        assert "Resuming past operator review requested at milestone 2" in caplog.text
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert "operator_review" not in state_of(env)
        assert seams.run_calls == []


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)
        seams = Seams(monkeypatch, amend=lambda p, n: 7)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(THREAD, PROJECT) == 0
        assert seams.ran == [1, 2]
        assert seams.amend_calls == [1, 1]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 exited 7 — continuing" in warnings
        assert state_of(env)["last_processed_milestone"] == 2

    async def test_exception_warns_and_continues(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)

        def fail(p, n):
            raise RuntimeError("fail")

        seams = Seams(monkeypatch, amend=fail)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(THREAD, PROJECT) == 0
        assert seams.ran == [1, 2]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 raised RuntimeError('fail') — continuing" in warnings


class TestCursorWrittenBeforeAmend:
    async def test_cursor_written_before_amend(self, env, monkeypatch):
        make_milestones(env, 1, 2)
        seen: list[int] = []

        def check(project_path, n):
            seen.append(json.loads((project_path / ".ai" / "foreman_state.json").read_text())["last_processed_milestone"])
            return 0

        Seams(monkeypatch, amend=check)
        assert await run_foreman(THREAD, PROJECT) == 0
        assert seen == [1, 2]


class TestLazyExports:
    def test_new_entries_present(self):
        assert orchestrator._LAZY_IMPORTS["run_foreman"] == "app.orchestrator.foreman"
        assert orchestrator._LAZY_IMPORTS["discover_milestones"] == "app.orchestrator.foreman"
        assert orchestrator.run_foreman is foreman.run_foreman
        assert orchestrator.discover_milestones is foreman.discover_milestones

    def test_no_prior_key_removed(self):
        for key, module in PRIOR_LAZY_IMPORTS.items():
            assert orchestrator._LAZY_IMPORTS[key] == module


# ---------------------------------------------------------------------------
# M26: direct seam tests for `_run_milestone` / `_extract_operator_review`.
# The CLI, git and prompt-helper boundaries are faked; `run_foreman` is not driven here.
# ---------------------------------------------------------------------------

_LIMIT_TEXT = "You've hit your session limit · resets 11:20am (America/Merida)"
_SENTINEL = "OPERATOR REVIEW REQUESTED:"


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def messages(self, level: int | None = None) -> list[str]:
        return [r.getMessage() for r in self.records if level is None or r.levelno == level]


class MilestoneHarness:
    """Fakes `tools.invoke_claude_cli` and the M24 git helpers around a direct `_run_milestone` call."""

    def __init__(self, monkeypatch, tmp_path, cli_results=None, commit=None, gate=None, intent=None):
        self.monkeypatch = monkeypatch
        self.project_path = tmp_path / "target"
        (self.project_path / ".ai" / "milestones").mkdir(parents=True)
        self.milestone_path = self.project_path / ".ai" / "milestones" / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n")
        self.cli_results = list(cli_results) if cli_results is not None else [(0, "", ""), (0, "", "")]
        self.cli_calls: list[dict] = []
        self.commit_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.intent_calls: list[tuple] = []
        self.events: list[str] = []
        self.infos_at_cli_call: list[list[str]] = []
        self.cli_delay = 0.0
        self.commit_result = commit if commit is not None else (0, "feat: MILESTONE_3 - Example Title")
        self.gate_result = gate
        self.intent_impl = intent
        self.detail: dict = {}
        self.logger = logging.getLogger("test.custom.logger")
        self.logger.setLevel(logging.DEBUG)
        self.handler = _ListHandler()
        self.logger.addHandler(self.handler)

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self._cli)
        monkeypatch.setattr(foreman, "_run_git_commit", self._commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self._gate)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self._intent)
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 1, 0),
        )

    def close(self):
        self.logger.removeHandler(self.handler)

    async def _cli(self, **kwargs):
        self.cli_calls.append(kwargs)
        self.infos_at_cli_call.append(list(self.infos))
        self.events.append(f"cli{len(self.cli_calls)}")
        if self.cli_delay:
            await asyncio.sleep(self.cli_delay)
        result = self.cli_results[len(self.cli_calls) - 1]
        if isinstance(result, BaseException):
            raise result
        return result

    async def _commit(self, project_path, milestone_number, milestone_path, logger):
        self.commit_calls.append((project_path, milestone_number, milestone_path, logger))
        self.events.append("commit")
        return self.commit_result

    async def _gate(self, project_path, milestone_number):
        self.gate_calls.append((project_path, milestone_number))
        if self.gate_result is not None:
            return self.gate_result
        return True, self.commit_result[1]

    async def _intent(self, project_path, logger):
        self.intent_calls.append((project_path, logger))
        self.events.append("intent")
        if self.intent_impl is not None:
            raise self.intent_impl
        return 0

    async def run(self, number=3, *, model="run-model", phase1_model=None, phase1_model_map=None,
                  timeout=77, effort=None, phase1_effort=None, detail=None):
        detail = {} if detail is None else detail
        self.detail = detail
        path = self.milestone_path
        if number != 3:
            path = self.project_path / ".ai" / "milestones" / f"MILESTONE_{number}.md"
            path.write_text(f"### Milestone {number}: Other\n")
        return await foreman._run_milestone(
            number, path, THREAD, self.project_path, model, phase1_model, phase1_model_map,
            "container", timeout, self.logger, detail, effort=effort, phase1_effort=phase1_effort,
        )

    @property
    def infos(self):
        return self.handler.messages(logging.INFO)

    @property
    def errors(self):
        return self.handler.messages(logging.ERROR)

    @property
    def warnings(self):
        return self.handler.messages(logging.WARNING)

    def all_messages(self):
        return self.handler.messages()


@pytest.fixture
def mh(monkeypatch, tmp_path):
    made: list[MilestoneHarness] = []

    def factory(**kwargs):
        for earlier in made:
            earlier.close()
        harness = MilestoneHarness(monkeypatch, tmp_path / f"h{len(made)}", **kwargs)
        made.append(harness)
        return harness

    yield factory
    for harness in made:
        harness.close()


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        extract = foreman._extract_operator_review
        assert extract("noise\n  OPERATOR REVIEW REQUESTED: foo\n") == "foo"
        assert extract("**OPERATOR REVIEW REQUESTED:** foo") is None
        assert extract("`OPERATOR REVIEW REQUESTED: foo`") is None
        assert extract(f"{_SENTINEL} first\nmid\n{_SENTINEL} second") == "second"
        assert extract(f"{_SENTINEL} " + "a" * 400) == "a" * 300
        assert extract(_SENTINEL) == "(no summary given)"
        assert extract(f"{_SENTINEL}   \n") == "(no summary given)"
        assert extract("nothing here") is None
        assert extract("") is None


class TestRunMilestoneOperatorReview:
    async def test_phase1_sentinel_is_ignored(self, mh):
        h = mh(cli_results=[(0, f"{_SENTINEL} nope", ""), (0, "fine", "")])
        assert await h.run() == MilestoneStatus.COMPLETE
        assert "operator_review" not in h.detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, mh):
        h = mh(cli_results=[(0, "", ""), (0, f"done\n{_SENTINEL} look here", "")])
        assert await h.run() == MilestoneStatus.COMPLETE
        assert h.detail["operator_review"] == "look here"
        assert len(h.commit_calls) == 1 and len(h.gate_calls) == 1
        assert "MILESTONE 3 Phase 2 requested operator review: look here" in h.warnings

    async def test_operator_review_preserved_on_commit_failure(self, mh):
        h = mh(cli_results=[(0, "", ""), (0, f"{_SENTINEL} look here", "")],
               commit=(1, "feat: MILESTONE_3"))
        assert await h.run() == MilestoneStatus.PHASE2_FAILED
        assert h.detail["reason"] == "commit_failed"
        assert h.detail["operator_review"] == "look here"


class TestRunMilestoneModelAndEffort:
    async def test_effort_parameter_threading(self, mh):
        h = mh()
        await h.run(1, model="test-model", effort="high", phase1_effort="medium")
        assert [c["effort"] for c in h.cli_calls] == ["medium", "high"]
        assert "MILESTONE 1 Phase 1 model=test-model effort=medium" in h.infos

        h = mh()
        await h.run(effort="low")
        assert [c["effort"] for c in h.cli_calls] == ["low", "low"]

        h = mh()
        await h.run()
        assert [c["effort"] for c in h.cli_calls] == [None, None]
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in h.infos

    async def test_dispatch_line_before_phase1_call(self, mh):
        h = mh(cli_results=[asyncio.TimeoutError()])
        assert await h.run() == MilestoneStatus.TIMEOUT
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in h.infos

    async def test_dispatch_line_is_already_logged_when_the_cli_is_called(self, mh):
        h = mh()
        await h.run()
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in h.infos_at_cli_call[0]

    async def test_phase1_model_resolution_in_milestone(self, mh):
        h = mh()
        await h.run(2, phase1_model_map={2: "sonnet"})
        assert "MILESTONE 2 Phase 1 model=sonnet effort=default" in h.infos
        assert [c["model"] for c in h.cli_calls] == ["sonnet", "run-model"]

        h = mh()
        await h.run(2, phase1_model="haiku")
        assert "MILESTONE 2 Phase 1 model=haiku effort=default" in h.infos
        assert [c["model"] for c in h.cli_calls] == ["haiku", "run-model"]

        h = mh()
        await h.run(2)
        assert [c["model"] for c in h.cli_calls] == ["run-model", "run-model"]

    async def test_timeout_is_forwarded_to_both_phases(self, mh):
        h = mh()
        await h.run(timeout=123)
        assert [c["timeout"] for c in h.cli_calls] == [123, 123]


class TestRunMilestoneFlow:
    async def test_every_phase_pins_project_path_as_cwd(self, mh):
        h = mh()
        assert await h.run() == MilestoneStatus.COMPLETE
        assert len(h.cli_calls) == 2
        for call in h.cli_calls:
            assert call["project_path"] == str(h.project_path)
            assert isinstance(call["project_path"], str)

    async def test_both_phases_receive_the_target_persona_path(self, mh):
        h = mh()
        await h.run()
        expected = str(Path(h.project_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in h.cli_calls] == [expected, expected]

    async def test_no_phase3_executed(self, mh):
        h = mh()
        assert await h.run() == MilestoneStatus.COMPLETE
        assert len(h.cli_calls) == 2
        assert not [k for k in h.detail if k.startswith("phase_3")]

    async def test_phase1_failure(self, mh):
        h = mh(cli_results=[(3, "", "boom")])
        assert await h.run() == MilestoneStatus.PHASE1_FAILED
        assert h.detail == {"phase": 1, "returncode": 3}
        assert len(h.cli_calls) == 1
        assert h.commit_calls == []
        assert "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'" in h.errors

    async def test_phase2_failure(self, mh):
        h = mh(cli_results=[(0, "", ""), (5, "", "bad")])
        assert await h.run() == MilestoneStatus.PHASE2_FAILED
        assert h.detail == {"phase": 2, "returncode": 5}
        assert h.commit_calls == []
        assert "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'" in h.errors

    async def test_clean_run_commits_and_completes(self, mh):
        h = mh()
        assert await h.run() == MilestoneStatus.COMPLETE
        assert h.detail == {}
        assert len(h.commit_calls) == 1 and len(h.gate_calls) == 1
        subject = "feat: MILESTONE_3 - Example Title"
        assert f"MILESTONE 3 committed: {subject}" in h.infos
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {subject})" in h.infos
        assert h.commit_calls[0][3] is h.logger
        assert h.gate_calls[0] == (h.project_path, 3)

    async def test_phase2_timeout_payload(self, mh):
        h = mh(cli_results=[(0, "", ""), asyncio.TimeoutError()])
        assert await h.run() == MilestoneStatus.TIMEOUT
        assert h.detail == {"phase": 2, "returncode": None, "timed_out": True}
        assert h.commit_calls == []

    async def test_phase1_timeout_payload(self, mh):
        h = mh(cli_results=[asyncio.TimeoutError()])
        assert await h.run() == MilestoneStatus.TIMEOUT
        assert h.detail == {"phase": 1, "returncode": None, "timed_out": True}
        assert h.intent_calls == []

    async def test_git_commit_failure_ends_milestone(self, mh):
        subject = "feat: MILESTONE_3 - Example Title"
        h = mh(commit=(1, subject))
        assert await h.run() == MilestoneStatus.PHASE2_FAILED
        assert h.detail == {
            "reason": "commit_failed", "phase": 2, "returncode": 1, "expected_subject": subject,
        }
        assert h.gate_calls == []
        assert (
            f"MILESTONE 3 commit FAILED with exit code 1 (subject {subject!r}). Cursor not advanced."
            in h.errors
        )

    async def test_written_subject_absent_on_complete(self, mh):
        h = mh()
        assert await h.run() == MilestoneStatus.COMPLETE
        assert "written_subject" not in h.detail

    async def test_canonical_commit_gate_failure_detail(self, mh):
        h = mh(cli_results=[(0, "", ""), (0, f"{_SENTINEL} look here", "")],
               gate=(False, "chore: something else"))
        assert await h.run() == MilestoneStatus.PHASE2_FAILED
        assert h.detail.pop("operator_review") == "look here"
        assert h.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": "feat: MILESTONE_3 - Example Title",
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "chore: something else",
        }
        assert h.errors[-1] == (
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: chore: something else\n"
            "Cursor not advanced."
        )

    async def test_detail_is_updated_in_place(self, mh):
        h = mh(cli_results=[(3, "", "boom")])
        detail = {"keep": "me"}
        await h.run(detail=detail)
        assert detail == {"keep": "me", "phase": 1, "returncode": 3}

    async def test_phase1_pause_detail_attribution(self, mh):
        h = mh(cli_results=[(1, _LIMIT_TEXT, "")])
        assert await h.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert h.detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(h.cli_calls) == 1

    async def test_phase2_pause_detail_attribution(self, mh):
        h = mh(cli_results=[(0, "", ""), (1, _LIMIT_TEXT, "")])
        assert await h.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert h.detail["phase"] == 2
        assert h.detail["reason"] == "usage_limit_pause"
        assert h.detail["returncode"] != -1
        assert "timed_out" not in h.detail
        assert h.commit_calls == []


class TestRunMilestoneLogLines:
    async def test_phase_exit_code_and_duration_lines(self, mh):
        h = mh(cli_results=[(0, "ok", ""), (0, "ok", "")])
        await h.run()
        for p in (1, 2):
            pattern = re.compile(
                rf"MILESTONE 3 Phase {p} exit_code=0 duration=\d+\.\ds stdout_tail='ok' stderr_tail=''"
            )
            assert len([m for m in h.infos if pattern.fullmatch(m)]) == 1

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, mh, phase):
        results = [asyncio.TimeoutError()] if phase == 1 else [(0, "", ""), asyncio.TimeoutError()]
        h = mh(cli_results=results)
        assert await h.run(timeout=42) == MilestoneStatus.TIMEOUT
        pattern = re.compile(rf"MILESTONE 3 Phase {phase} TIMEOUT after \d+\.\ds \(limit=42s\)")
        assert len([m for m in h.errors if pattern.fullmatch(m)]) == 1
        assert not [m for m in h.all_messages() if f"Phase {phase} exit_code=" in m]
        assert h.detail == {"phase": phase, "returncode": None, "timed_out": True}

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_emits_result_line(self, mh, phase):
        results = [(3, "out", "boom")] if phase == 1 else [(0, "", ""), (3, "out", "boom")]
        h = mh(cli_results=results)
        await h.run()
        lines = [m for m in h.infos if f"MILESTONE 3 Phase {phase} exit_code=" in m]
        assert len(lines) == 1
        assert "exit_code=3" in lines[0]
        assert lines[0].endswith("stdout_tail='out' stderr_tail='boom'")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_emits_result_line(self, mh, phase):
        results = [(1, _LIMIT_TEXT, "")] if phase == 1 else [(0, "", ""), (1, _LIMIT_TEXT, "")]
        h = mh(cli_results=results)
        assert await h.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        lines = [m for m in h.infos if f"MILESTONE 3 Phase {phase} exit_code=" in m]
        assert len(lines) == 1
        assert "exit_code=1" in lines[0]
        assert f"stdout_tail={_LIMIT_TEXT!r}" in lines[0]

    async def test_phase_log_tail_bounding(self, mh):
        h = mh(cli_results=[(3, "", "x" * 400 + "y" * 500)])
        await h.run()
        assert f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}" in h.errors

        blob = "x" * 400 + "y" * 500
        h = mh(cli_results=[(3, blob, blob)])
        await h.run()
        line = [m for m in h.infos if "Phase 1 exit_code=" in m][0]
        assert line.endswith(f"stdout_tail={'y' * 500!r} stderr_tail={'y' * 500!r}")

    async def test_caller_supplied_logger_used(self, mh, caplog):
        h = mh()
        with caplog.at_level(logging.DEBUG):
            await h.run()
        assert h.infos
        milestone_records = [r for r in caplog.records if r.getMessage().startswith(("MILESTONE", "PHASE 2"))]
        assert milestone_records
        assert {r.name for r in milestone_records} == {"test.custom.logger"}
        assert not [r for r in caplog.records if r.name == foreman.logger.name]


class TestRunMilestonePhase2Prompt:
    async def test_phase1_stdout_and_duration_reach_phase2_prompt(self, mh, monkeypatch):
        h = mh(cli_results=[(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), (0, "", "")])
        await h.run()
        prompt2 = h.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt2
        assert "PHASE1-STDERR-MARK" not in prompt2

        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        h = mh()
        h.cli_delay = 0.2
        await h.run()
        prompt2 = h.cli_calls[1]["prompt"]
        assert "NOTE: Phase 1 took" in prompt2
        assert "Phase 1 completed in 0.0s" not in prompt2


class TestRunMilestoneIntentToAdd:
    async def test_called_once_between_the_cli_calls(self, mh):
        h = mh()
        assert await h.run() == MilestoneStatus.COMPLETE
        assert h.intent_calls == [(h.project_path, h.logger)]
        assert h.events == ["cli1", "intent", "cli2", "commit"]

    @pytest.mark.parametrize("kind", ["failed", "timeout", "pause"])
    async def test_not_called_when_phase1_does_not_succeed(self, mh, kind):
        result = {
            "failed": (3, "", "boom"),
            "timeout": asyncio.TimeoutError(),
            "pause": (1, _LIMIT_TEXT, ""),
        }[kind]
        h = mh(cli_results=[result])
        assert await h.run() != MilestoneStatus.COMPLETE
        assert h.intent_calls == []

    async def test_exception_is_non_fatal(self, mh):
        h = mh(intent=RuntimeError("x"))
        assert await h.run() == MilestoneStatus.COMPLETE
        assert h.warnings == ["MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing"]
        assert len(h.cli_calls) == 2 and len(h.commit_calls) == 1

    async def test_cancellation_propagates(self, mh):
        h = mh(intent=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await h.run()
        assert len(h.cli_calls) == 1


class TestRunMilestoneSideEffects:
    async def test_no_session_log_file_written(self, mh):
        h = mh()
        before = sorted(p.relative_to(h.project_path) for p in h.project_path.rglob("*"))
        assert await h.run() == MilestoneStatus.COMPLETE
        after = sorted(p.relative_to(h.project_path) for p in h.project_path.rglob("*"))
        assert after == before
        assert not (h.project_path / ".ai" / "foreman_session.log").exists()

    async def test_amend_is_not_called_from_the_body(self, mh, monkeypatch):
        h = mh()
        calls = []

        async def amend(*args, **kwargs):
            calls.append(args)
            return 0

        monkeypatch.setattr(foreman, "_run_git_amend", amend)
        await h.run()
        assert calls == []


# ---------------------------------------------------------------------------
# M27: loop-level integration. `run_foreman` runs with the REAL `_run_milestone` body; only the
# CLI, the recovery config and the four git helpers are faked. The thread database is a real
# file under tmp_path (a second connection must see what the loop wrote), never the shared DB.
# ---------------------------------------------------------------------------

_LOOP_LIMIT_TEXT = "You've hit your session limit · resets 11:20am (America/Merida)"


class LoopHarness:
    """File-backed `run_foreman` harness: fake CLI + git helpers, real `_run_milestone`."""

    def __init__(self, monkeypatch, tmp_path):
        self.root = tmp_path
        self.db_path = tmp_path / "data" / "threads.db"
        self.project = tmp_path / "data" / PROJECT
        (self.project / ".ai" / "milestones").mkdir(parents=True)
        self.cli_script: list = []
        self.cli_calls: list[dict] = []
        self.amend_calls: list[tuple] = []
        self.milestone_calls: list[tuple] = []
        self.verify_result = None
        self._real_run_milestone = foreman._run_milestone

        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 1, 0),
        )
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self._cli)
        monkeypatch.setattr(foreman, "_run_git_commit", self._commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self._verify)
        monkeypatch.setattr(foreman, "_run_git_amend", self._amend)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self._intent)
        monkeypatch.setattr(foreman, "_run_milestone", self._spy)

    async def _cli(self, **kwargs):
        self.cli_calls.append(kwargs)
        if len(self.cli_calls) <= len(self.cli_script):
            return self.cli_script[len(self.cli_calls) - 1]
        return (0, "", "")

    async def _commit(self, project_path, milestone_number, milestone_path, logger):
        return 0, f"feat: MILESTONE_{milestone_number} - Title"

    async def _verify(self, project_path, milestone_number):
        if self.verify_result is not None:
            return self.verify_result
        return True, f"feat: MILESTONE_{milestone_number} - Title"

    async def _amend(self, project_path, logger):
        self.amend_calls.append((project_path, logger))
        return 0

    async def _intent(self, project_path, logger):
        return 0

    async def _spy(self, *args, **kwargs):
        self.milestone_calls.append((args, kwargs))
        return await self._real_run_milestone(*args, **kwargs)

    def milestones(self, *numbers: int) -> None:
        make_milestones(self.root, *numbers)

    def ends(self) -> list[dict]:
        return [e for e in events_of(self.root) if e["event_type"] == "MILESTONE_END"]

    def state_file(self) -> Path:
        return self.project / ".ai" / "foreman_state.json"


@pytest.fixture
def loop(monkeypatch, tmp_path):
    return LoopHarness(monkeypatch, tmp_path)


async def _persisted_status(db_path: Path, thread_uuid: str) -> str | None:
    repo2 = persistence.ThreadRepository(db_path=str(db_path))
    try:
        row = await repo2.read(thread_uuid)
        return None if row is None else row.status
    finally:
        await repo2.close()


def _row_uuids(db_path: Path) -> list[str]:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        return [r[0] for r in conn.execute("SELECT uuid FROM threads")]
    finally:
        conn.close()


class TestLoopReadMissPersistence:
    async def test_read_miss_row_survives_a_second_connection(self, loop):
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT) == 0
        repo2 = persistence.ThreadRepository(db_path=str(loop.db_path))
        try:
            row = await repo2.read(THREAD)
            assert row is not None
            assert row.status == "complete"
        finally:
            await repo2.close()

    async def test_upper_case_uuid_is_inserted_canonically_once(self, loop, caplog):
        raw_uuid = THREAD.upper()
        assert raw_uuid != str(uuid.UUID(raw_uuid))
        loop.milestones(1)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(raw_uuid, PROJECT) == 0
        assert f"thread {THREAD} not found in" in caplog.text
        assert _row_uuids(loop.db_path) == [THREAD]
        assert await _persisted_status(loop.db_path, THREAD) == "complete"

        caplog.clear()
        loop.milestones(2)
        with caplog.at_level(logging.WARNING):
            assert await run_foreman(raw_uuid, PROJECT) == 0
        assert "not found" not in caplog.text
        assert _row_uuids(loop.db_path) == [THREAD]
        assert [c[0][0] for c in loop.milestone_calls] == [1, 2]


class TestLoopTimeoutPropagation:
    async def test_timeout_reaches_the_cli_in_both_phases(self, loop):
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT, timeout=450) == 0
        assert len(loop.cli_calls) == 2
        assert [c["timeout"] for c in loop.cli_calls] == [450, 450]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "configured-model")
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT, model=None) == 0
        assert len(loop.cli_calls) == 2
        assert [c["model"] for c in loop.cli_calls] == ["configured-model", "configured-model"]


class TestLoopEffortResolution:
    async def test_effort_reaches_start_payload_and_the_seam(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT, phase1_effort="low") == 0
        start = events_of(loop.root)[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        (_, kwargs) = loop.milestone_calls[0]
        assert kwargs["effort"] == "xhigh"
        assert kwargs["phase1_effort"] == "low"

    async def test_start_payload_carries_resolved_values_not_raw_none(self, loop, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        loop.milestones(1)
        assert await run_foreman(
            THREAD, PROJECT, phase1_effort=None, phase1_model=None, phase1_model_map=None
        ) == 0
        start = events_of(loop.root)[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == start["model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, loop):
        loop.milestones(1, 2)
        loop.cli_script = [(0, "", ""), (0, "", ""), (9, "", "err")]
        assert await run_foreman(THREAD, PROJECT) == 1
        end = loop.ends()[-1]
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        assert await _persisted_status(loop.db_path, THREAD) == "phase1_failed"


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, loop):
        loop.milestones(1)
        assert await run_foreman(
            THREAD, PROJECT, timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"},
            phase1_effort="low",
        ) == 0
        ((args, kwargs),) = loop.milestone_calls
        assert len(args) == 11
        assert isinstance(args[10], dict)
        assert args[:10] == (
            1, loop.project / ".ai" / "milestones" / "MILESTONE_1.md", THREAD, loop.project,
            "cfg-model", "p1", {1: "mapped"}, f"{PROJECT}-delta-1", 99, foreman.logger,
        )
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, loop):
        loop.milestones(4)
        loop.cli_script = [(0, "", ""), (7, "", "bad")]
        assert await run_foreman(THREAD, PROJECT) == 1
        assert [c[0][0] for c in loop.milestone_calls] == [4]
        start, end = events_of(loop.root)
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == f"{PROJECT}-delta-1"
        for key in ("model", "phase1_model", "effort", "phase1_effort"):
            assert key in start
        for ev in (start, end):
            assert "milestone_number" not in ev
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)


class TestLoopExecutionPaths:
    async def test_phase2_usage_limit_pauses_the_loop(self, loop):
        loop.milestones(1, 2)
        loop.cli_script = [(0, "", ""), (1, "", _LOOP_LIMIT_TEXT)]
        assert await run_foreman(THREAD, PROJECT) == 2
        assert not loop.state_file().exists()
        assert loop.amend_calls == []
        end = loop.ends()[-1]
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert await _persisted_status(loop.db_path, THREAD) == "paused_usage_limit"

    async def test_green_milestone_advances_the_cursor(self, loop):
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT) == 0
        assert len(loop.cli_calls) == 2
        end = loop.ends()[-1]
        assert end["status"] == "complete"
        assert not [k for k in end if k.startswith("phase_3")]
        assert state_of(loop.root)["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure_through_the_loop(self, loop, monkeypatch, caplog):
        from unittest.mock import AsyncMock

        monkeypatch.setattr(
            foreman, "_verify_canonical_commit", AsyncMock(return_value=(False, "chore: wrong subject"))
        )
        loop.milestones(1)
        with caplog.at_level(logging.ERROR):
            assert await run_foreman(THREAD, PROJECT) == 1
        assert not loop.state_file().exists()
        end = loop.ends()[-1]
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "chore: wrong subject"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("PHASE 2 COMPLETION CHECK: FAILED" in m for m in errors)
        assert any("Cursor not advanced." in m for m in errors)

    async def test_completed_milestone_amends_once_with_the_module_logger(self, loop):
        loop.milestones(1)
        assert await run_foreman(THREAD, PROJECT) == 0
        assert len(loop.amend_calls) == 1
        project_path, amend_logger = loop.amend_calls[0]
        assert project_path == loop.project
        assert amend_logger is foreman.logger


# ---------------------------------------------------------------------------
# M27: signature and identity detectors. A value-level test cannot see a shape.
# ---------------------------------------------------------------------------

def test_invoke_with_recovery_signature():
    import inspect

    params = inspect.signature(foreman._invoke_with_recovery).parameters
    assert list(params) == [
        "prompt", "project_path", "milestone_number", "phase", "model", "timeout", "recovery", "effort",
    ]
    assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    for name in list(params)[1:]:
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
    assert "logger" not in params


def test_run_git_amend_signature():
    import inspect

    sig = inspect.signature(foreman._run_git_amend)
    assert list(sig.parameters) == ["project_path", "logger"]
    assert sig.return_annotation is int


def test_foreman_module_logger_identity():
    assert foreman.logger.name == foreman.__name__


def test_run_milestone_signature():
    import inspect

    # The loop harness replaces `foreman._run_milestone` only inside its own tests (monkeypatch).
    params = inspect.signature(foreman._run_milestone).parameters
    assert list(params) == [
        "milestone_number", "milestone_path", "thread_id", "project_path", "model", "phase1_model",
        "phase1_model_map", "container_name", "timeout", "logger", "detail", "effort", "phase1_effort",
    ]
    for name in ("effort", "phase1_effort"):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert params[name].default is None
