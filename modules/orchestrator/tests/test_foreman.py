"""Non-execution unit tests for the Foreman engine core (M22).

Both execution seams (_run_milestone, _run_git_amend) are always faked.
"""
import asyncio
import inspect
import json
import logging
import os
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import aiosqlite
import pytest

import app.core.persistence as persistence
import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import MilestoneStatus

TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TID_UPPER = TID.upper()
assert TID_UPPER != TID

PRIOR_LAZY_KEYS = {
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
    "log_event",
    "MILESTONE_START",
    "MILESTONE_END",
}


def _make_project(root: Path, numbers=(1,), name="proj") -> Path:
    project = root / "data" / name
    mdir = project / ".ai" / "milestones"
    mdir.mkdir(parents=True)
    for n in numbers:
        (mdir / f"MILESTONE_{n}.md").write_text(f"m{n}", encoding="utf-8")
    return project


def _state(project: Path) -> dict:
    return json.loads((project / ".ai" / "foreman_state.json").read_text(encoding="utf-8"))


def _events(project: Path, thread_id: str = TID) -> list[dict]:
    path = project / ".claude" / f"{thread_id}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class RecordingRepo(persistence.ThreadRepository):
    """ThreadRepository over :memory: that records the db_path and lifecycle."""

    instances: list = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(db_path=":memory:")
        self.requested_db_path = db_path
        self.closed = False
        self.read_uuids: list[str] = []
        self.statuses: list[str] = []
        RecordingRepo.instances.append(self)

    async def read(self, uuid):
        self.read_uuids.append(uuid)
        return await super().read(uuid)

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self):
        self.closed = True
        await super().close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Framework root at tmp_path; fake seams; recording repo."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "default-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    RecordingRepo.instances = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", RecordingRepo)

    class Env:
        root = tmp_path
        calls: list = []
        amends: list = []
        statuses: dict = {}
        details: dict = {}
        amend_fn = None

    e = Env()
    e.calls = []
    e.amends = []
    e.statuses = {}
    e.details = {}

    async def fake_run_milestone(number, path, thread_id, project_path, model, phase1_model,
                                 phase1_model_map, container_name, timeout, logger, detail,
                                 *, effort=None, phase1_effort=None):
        e.calls.append({
            "number": number, "thread_id": thread_id, "model": model, "logger": logger,
            "container": container_name, "effort": effort, "phase1_effort": phase1_effort,
            "timeout": timeout,
        })
        detail.update(e.details.get(number, {}))
        return e.statuses.get(number, MilestoneStatus.COMPLETE)

    async def fake_amend(project_path, logger):
        e.amends.append(project_path)
        if e.amend_fn is not None:
            return e.amend_fn(project_path)
        return 0

    monkeypatch.setattr(foreman, "_run_milestone", fake_run_milestone)
    monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
    return e


class TestMilestoneStatus:
    def test_milestone_status_members(self):
        assert {m.name: m.value for m in MilestoneStatus} == {
            "COMPLETE": "complete",
            "PHASE1_FAILED": "phase1_failed",
            "PHASE2_FAILED": "phase2_failed",
            "TIMEOUT": "timeout",
            "PAUSED_USAGE_LIMIT": "paused_usage_limit",
        }
        assert MilestoneStatus.TIMEOUT == "timeout"
        assert not hasattr(MilestoneStatus, "PHASE3_PENDING")
        assert len(MilestoneStatus) == 5


class TestResolveProjectRoot:
    def test_env_tier(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        assert foreman._resolve_project_root() == tmp_path

    def test_empty_env_is_ignored(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == Path.cwd()
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")

    def test_container_app_tier(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == Path.cwd()
        assert Path.cwd().samefile(tmp_path)

    def test_app_root_exists_is_a_bool(self):
        assert isinstance(foreman._app_root_exists(), bool)


class TestResolvePhase1Model:
    def test_milestone_key_wins(self):
        assert foreman.resolve_phase1_model(5, "p", {5: "five", "default": "d"}, "m") == "five"

    def test_default_key_next(self):
        assert foreman.resolve_phase1_model(5, "p", {1: "one", "default": "d"}, "m") == "d"

    def test_phase1_model_next(self):
        assert foreman.resolve_phase1_model(5, "p", {1: "one"}, "m") == "p"
        assert foreman.resolve_phase1_model(5, "p", None, "m") == "p"

    def test_model_last(self):
        assert foreman.resolve_phase1_model(5, None, None, "m") == "m"
        assert foreman.resolve_phase1_model(5, None, None, None) is None

    def test_none_in_map_falls_through(self):
        assert foreman.resolve_phase1_model(5, None, {5: None, "default": None}, "m") == "m"

    def test_effort_override_and_fallback(self):
        assert foreman.resolve_phase1_effort("high", "low") == "high"
        assert foreman.resolve_phase1_effort(None, "low") == "low"
        assert foreman.resolve_phase1_effort(None, None) is None


class TestDiscoverMilestones:
    def test_whole_filename_regex_and_decoys(self, tmp_path):
        mdir = tmp_path / "m"
        mdir.mkdir()
        for name in ("MILESTONE_3.md", "MILESTONE_3_old.md", "MILESTONE_3x.md",
                     "MILESTONE_3.md.bak", "MILESTONE_PLAN_SD_03b.md"):
            (mdir / name).write_text("x")
        assert foreman.discover_milestones(mdir) == [(3, mdir / "MILESTONE_3.md")]

    def test_numeric_ascending_order(self, tmp_path):
        mdir = tmp_path / "m"
        mdir.mkdir()
        for n in (10, 2, 1):
            (mdir / f"MILESTONE_{n}.md").write_text("x")
        assert [n for n, _ in foreman.discover_milestones(mdir)] == [1, 2, 10]

    def test_cursor_filtering(self, tmp_path):
        project = _make_project(tmp_path, (1, 2, 3))
        mdir = project / ".ai" / "milestones"
        foreman._write_state(project, {"last_processed_milestone": 2})
        assert foreman.discover_milestones(mdir, project_path=project) == [(3, mdir / "MILESTONE_3.md")]
        assert [n for n, _ in foreman.discover_milestones(mdir)] == [1, 2, 3]

    def test_no_state_file_returns_all(self, tmp_path):
        project = _make_project(tmp_path, (1, 2))
        mdir = project / ".ai" / "milestones"
        assert [n for n, _ in foreman.discover_milestones(mdir, project_path=project)] == [1, 2]

    @pytest.mark.parametrize("bad", ["2", True, 2.5, None])
    def test_non_int_cursor_ignored(self, tmp_path, bad):
        project = _make_project(tmp_path, (1, 2, 3))
        mdir = project / ".ai" / "milestones"
        foreman._write_state(project, {"last_processed_milestone": bad})
        assert [n for n, _ in foreman.discover_milestones(mdir, project_path=project)] == [1, 2, 3]

    def test_return_shape(self, tmp_path):
        project = _make_project(tmp_path, (1, 2))
        result = foreman.discover_milestones(project / ".ai" / "milestones", project_path=project)
        assert isinstance(result, list)
        for item in result:
            assert isinstance(item, tuple) and len(item) == 2
            assert isinstance(item[0], int) and isinstance(item[1], Path)


class TestStateFileWrites:
    def test_a_failed_replace_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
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

    def test_write_creates_ai_dir(self, tmp_path):
        target = tmp_path / "fresh"
        foreman._write_state(target, {"a": 1})
        assert foreman._read_state(target) == {"a": 1}

    def test_missing_and_non_dict_state(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("[1, 2]")
        assert foreman._read_state(tmp_path) == {}
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(
            tmp_path,
            {"last_processed_milestone": True, "operator_review": {"milestone": True, "summary": "s"}},
        )
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_review_read_when_valid(self, tmp_path):
        entry = {"milestone": 2, "summary": "s"}
        foreman._write_state(tmp_path, {"operator_review": entry})
        assert foreman._read_operator_review(tmp_path) == entry
        foreman._write_state(tmp_path, {"operator_review": "nope"})
        assert foreman._read_operator_review(tmp_path) is None

    def test_corrupt_json_raises(self, tmp_path):
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("{not json")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(tmp_path)
        with pytest.raises(json.JSONDecodeError):
            foreman._read_cursor(tmp_path)

    async def test_state_file_preserves_unrelated_keys(self, env):
        project = _make_project(env.root, (1, 2, 3))
        foreman._write_state(project, {"custom_key": "preserved", "phase3_pending": 1})
        assert await foreman.run_foreman(TID, "proj") == 0
        state = _state(project)
        assert state["custom_key"] == "preserved"
        assert state["phase3_pending"] == 1
        assert state["last_processed_milestone"] == 3


class TestRunForemanValidationAndPaths:
    async def test_missing_project_dir_raises(self, env):
        with pytest.raises(FileNotFoundError, match="project directory not found"):
            await foreman.run_foreman(TID, "nope")

    async def test_missing_milestones_dir_raises(self, env):
        (env.root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(FileNotFoundError, match="milestones directory not found"):
            await foreman.run_foreman(TID, "proj")

    async def test_invalid_thread_id_raises(self, env):
        _make_project(env.root)
        with pytest.raises(ValueError):
            await foreman.run_foreman("not-a-uuid", "proj")

    async def test_empty_milestones_prints_and_exits_0(self, env, capsys):
        _make_project(env.root, ())
        assert await foreman.run_foreman(TID, "proj") == 0
        assert "No unprocessed milestones found. Exiting." in capsys.readouterr().out
        assert env.calls == []

    async def test_database_sits_at_framework_root(self, env):
        _make_project(env.root)
        assert await foreman.run_foreman(TID, "proj") == 0
        (repo,) = RecordingRepo.instances
        assert repo.requested_db_path == str((env.root / "data" / "threads.db").absolute())
        assert repo.closed is True

    async def test_repo_closed_when_milestone_raises(self, env, monkeypatch):
        _make_project(env.root)

        async def raising(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(foreman, "_run_milestone", raising)
        with pytest.raises(RuntimeError, match="boom"):
            await foreman.run_foreman(TID, "proj")
        (repo,) = RecordingRepo.instances
        assert repo.closed is True

    async def test_events_land_in_the_thread_rows_uuid_file(self, env):
        project = _make_project(env.root)
        assert await foreman.run_foreman(TID_UPPER, "proj") == 0
        assert (project / ".claude" / f"{TID}.jsonl").is_file()
        assert not (project / ".claude" / f"{TID_UPPER}.jsonl").exists()
        (repo,) = RecordingRepo.instances
        assert repo.read_uuids == [TID]
        for entry in _events(project):
            assert entry["thread_id"] == TID

    async def test_existing_row_read_by_canonical_uuid(self, env, monkeypatch, caplog):
        _make_project(env.root)
        seeded = {}
        original_read = RecordingRepo.read

        async def seeding_read(self, uuid_):
            if not seeded:
                seeded["row"] = await self.create(uuid=TID)
            return await original_read(self, uuid_)

        monkeypatch.setattr(RecordingRepo, "read", seeding_read)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID_UPPER, "proj") == 0
        assert not [r for r in caplog.records if "not found" in r.getMessage()]

    async def test_missing_row_is_seeded_with_warning(self, env, caplog):
        _make_project(env.root)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, "proj") == 0
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(f"thread {TID} not found in" in m for m in msgs)
        (repo,) = RecordingRepo.instances
        assert repo.statuses == ["complete"]

    async def test_seam_receives_canonical_uuid_and_module_logger(self, env):
        _make_project(env.root)
        await foreman.run_foreman(TID_UPPER, "proj", container_name="c1", timeout=9,
                                  effort="high", phase1_effort="low")
        (call,) = env.calls
        assert call["thread_id"] == str(uuid.UUID(TID_UPPER)) == TID
        assert call["logger"] is foreman.logger
        assert call["container"] == "c1"
        assert call["timeout"] == 9
        assert call["effort"] == "high" and call["phase1_effort"] == "low"

    async def test_defaults_resolved(self, env):
        _make_project(env.root)
        await foreman.run_foreman(TID, "proj")
        (call,) = env.calls
        assert call["container"] == "proj-delta-1"
        assert call["model"] == "default-model"
        assert call["effort"] is None

    async def test_start_and_end_payloads_are_flat(self, env):
        project = _make_project(env.root, (7,))
        env.details[7] = {"phase": 2, "returncode": 0}
        await foreman.run_foreman(
            TID, "proj", phase1_model_map={7: "seven"}, phase1_effort="low", effort="high"
        )
        start, end = _events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        for entry in (start, end):
            assert entry["milestone_index"] == 7
            assert entry["milestone_name"] == "MILESTONE_7"
            assert "payload" not in entry
        assert start["container"] == "proj-delta-1"
        assert start["model"] == "default-model"
        assert start["phase1_model"] == "seven"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert end["status"] == "complete"
        assert isinstance(end["duration_seconds"], float)
        assert end["phase"] == 2 and end["returncode"] == 0

    async def test_end_payload_hardcodes_no_discriminators(self, env):
        project = _make_project(env.root)
        await foreman.run_foreman(TID, "proj")
        end = _events(project)[-1]
        assert "phase" not in end and "returncode" not in end and "reason" not in end


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_returns_1_and_stops(self, env, status):
        project = _make_project(env.root, (1, 2))
        env.statuses[1] = status
        assert await foreman.run_foreman(TID, "proj") == 1
        assert [c["number"] for c in env.calls] == [1]
        assert env.amends == []
        assert not (project / ".ai" / "foreman_state.json").exists()
        (repo,) = RecordingRepo.instances
        assert repo.statuses == [status.value]
        assert _events(project)[-1]["status"] == status.value

    async def test_failure_after_success_keeps_cursor(self, env):
        project = _make_project(env.root, (1, 2))
        env.statuses[2] = MilestoneStatus.PHASE2_FAILED
        assert await foreman.run_foreman(TID, "proj") == 1
        assert _state(project)["last_processed_milestone"] == 1
        assert len(env.amends) == 1


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, env):
        project = _make_project(env.root, (1, 2))
        env.statuses[1] = MilestoneStatus.PAUSED_USAGE_LIMIT
        assert await foreman.run_foreman(TID, "proj") == 2
        assert [c["number"] for c in env.calls] == [1]
        assert env.amends == []
        assert not (project / ".ai" / "foreman_state.json").exists()
        (repo,) = RecordingRepo.instances
        assert repo.statuses == ["paused_usage_limit"]


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, env, caplog):
        _make_project(env.root, (1, 2))
        env.amend_fn = lambda p: 7
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, "proj") == 0
        assert [c["number"] for c in env.calls] == [1, 2]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 exited 7 — continuing" in msgs

    async def test_exception_warns_and_continues(self, env, caplog):
        project = _make_project(env.root, (1, 2))

        def raiser(p):
            raise RuntimeError("git failed")

        env.amend_fn = raiser
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, "proj") == 0
        assert [c["number"] for c in env.calls] == [1, 2]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert f"commit amendment for milestone 2 raised {RuntimeError('git failed')!r} — continuing" in msgs
        assert _state(project)["last_processed_milestone"] == 2


class TestCursorWrittenBeforeAmend:
    async def test_cursor_written_before_amend(self, env):
        project = _make_project(env.root, (1, 2))
        seen = []

        def reader(p):
            seen.append(_state(p)["last_processed_milestone"])
            return 0

        env.amend_fn = reader
        assert await foreman.run_foreman(TID, "proj") == 0
        assert seen == [1, 2]


BANNER_1 = (
    "===== FOREMAN PAUSED (operator review) — milestone 1 ===== "
    "check this. Milestone 1 is committed and the cursor advanced; "
    "read .ai/RETROSPECTIVE.md § \"Operator Review Requested\" for milestone 1, "
    "act, and re-run the Foreman to resume from milestone 2. ======"
)


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, env, caplog):
        project = _make_project(env.root, (1, 2))
        env.details[1] = {"operator_review": "check this"}
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, "proj") == 2
        assert [c["number"] for c in env.calls] == [1]
        assert len(env.amends) == 1
        state = _state(project)
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": "check this"}
        (repo,) = RecordingRepo.instances
        assert repo.statuses[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == BANNER_1

    async def test_operator_review_acknowledged_resume(self, env, caplog):
        project = _make_project(env.root, (1, 2))
        env.details[1] = {"operator_review": "check this"}
        assert await foreman.run_foreman(TID, "proj") == 2
        env.calls.clear()
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, "proj") == 0
        msgs = [r.getMessage() for r in caplog.records]
        assert "Resuming past operator review requested at milestone 1" in msgs
        assert [c["number"] for c in env.calls] == [2]
        state = _state(project)
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 2

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(self, env, capsys):
        project = _make_project(env.root, (1,))
        foreman._write_state(
            project,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        assert await foreman.run_foreman(TID, "proj") == 0
        assert "No unprocessed milestones found. Exiting." in capsys.readouterr().out
        assert _state(project) == {"last_processed_milestone": 1}
        assert env.calls == []

    async def test_unacknowledged_review_is_not_cleared(self, env):
        project = _make_project(env.root, (1,))
        seeded = {"operator_review": {"milestone": 1, "summary": "s"}}
        foreman._write_state(project, seeded)
        env.statuses[1] = MilestoneStatus.PHASE1_FAILED
        assert await foreman.run_foreman(TID, "proj") == 1
        assert _state(project) == seeded

    async def test_review_above_cursor_is_not_cleared(self, env):
        project = _make_project(env.root, (2,))
        seeded = {"last_processed_milestone": 1, "operator_review": {"milestone": 2, "summary": "s"}}
        foreman._write_state(project, seeded)
        env.statuses[2] = MilestoneStatus.PHASE1_FAILED
        assert await foreman.run_foreman(TID, "proj") == 1
        assert _state(project) == seeded


class TestLazyExports:
    def test_new_entries_present(self):
        assert orchestrator._LAZY_IMPORTS["run_foreman"] == "app.orchestrator.foreman"
        assert orchestrator._LAZY_IMPORTS["discover_milestones"] == "app.orchestrator.foreman"
        assert orchestrator.run_foreman is foreman.run_foreman
        assert orchestrator.discover_milestones is foreman.discover_milestones

    def test_no_prior_key_removed(self):
        assert PRIOR_LAZY_KEYS <= set(orchestrator._LAZY_IMPORTS)


class TestLibraryOnly:
    def test_no_cli_surface(self):
        assert not hasattr(foreman, "main")
        assert not hasattr(foreman, "parse_arguments")


# ---------------------------------------------------------------------------
# M26 — `_run_milestone` execution body and `_extract_operator_review`.
# These tests call the real body directly; the CLI and the git helpers are faked.
# ---------------------------------------------------------------------------

M26_SUBJECT = "feat: MILESTONE_3 - Example Title"
M26_LOGGER_NAME = "m26.caller"


class _M26Harness:
    def __init__(self, tmp_path: Path):
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.milestone_path = self.project / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n", encoding="utf-8")
        self.results: list = []
        self.cli_calls: list[dict] = []
        self.order: list[str] = []
        self.intent_calls: list[tuple] = []
        self.intent_exc: BaseException | None = None
        self.commit_result = (0, M26_SUBJECT)
        self.commit_calls: list[tuple] = []
        self.gate_result = (True, M26_SUBJECT)
        self.gate_calls: list[tuple] = []
        self.cli_delay = 0.0
        self.logger = logging.getLogger(M26_LOGGER_NAME)

    def queue(self, *results):
        self.results = list(results)

    async def run(self, **overrides):
        kwargs = dict(
            milestone_number=3,
            milestone_path=self.milestone_path,
            thread_id=TID,
            project_path=self.project,
            model="run-model",
            phase1_model=None,
            phase1_model_map=None,
            container_name="c",
            timeout=7,
            logger=self.logger,
            detail={},
        )
        kwargs.update(overrides)
        status = await foreman._run_milestone(**kwargs)
        return status, kwargs["detail"]


@pytest.fixture
def rm(tmp_path, monkeypatch, caplog):
    h = _M26Harness(tmp_path)
    h.queue((0, "p1 out", ""), (0, "p2 out", ""))
    caplog.set_level(logging.DEBUG)

    monkeypatch.setattr(
        foreman.config_loader,
        "get_recovery_config",
        lambda: foreman.config_loader.RecoveryConfig(
            api_retry_max=0, api_retry_base_delay_seconds=0, usage_limit_wait_cap_minutes=0
        ),
    )

    async def fake_cli(**kwargs):
        h.cli_calls.append(kwargs)
        h.order.append(f"cli{len(h.cli_calls)}")
        if h.cli_delay and len(h.cli_calls) == 1:
            await asyncio.sleep(h.cli_delay)
        item = h.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def fake_intent(project_path, logger):
        h.order.append("intent")
        h.intent_calls.append((project_path, logger))
        if h.intent_exc is not None:
            raise h.intent_exc
        return 0

    async def fake_commit(project_path, milestone_number, milestone_path, logger):
        h.order.append("commit")
        h.commit_calls.append((project_path, milestone_number, milestone_path, logger))
        return h.commit_result

    async def fake_gate(project_path, milestone_number):
        h.order.append("gate")
        h.gate_calls.append((project_path, milestone_number))
        return h.gate_result

    async def must_not_amend(*a, **k):
        raise AssertionError("_run_git_amend must not be called from _run_milestone")

    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
    monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
    monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
    monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
    monkeypatch.setattr(foreman, "_run_git_amend", must_not_amend)

    h.caplog = caplog
    return h


def _caller_records(h) -> list:
    return [r for r in h.caplog.records if r.name == M26_LOGGER_NAME]


def _msgs(h, level=None) -> list[str]:
    return [
        r.getMessage()
        for r in _caller_records(h)
        if level is None or r.levelno == level
    ]


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        f = foreman._extract_operator_review
        assert f("  OPERATOR REVIEW REQUESTED: foo") == "foo"
        assert f("**OPERATOR REVIEW REQUESTED:** foo") is None
        assert f("`OPERATOR REVIEW REQUESTED: foo`") is None
        assert f("x\nOPERATOR REVIEW REQUESTED: one\ny\nOPERATOR REVIEW REQUESTED: two\n") == "two"
        assert f("OPERATOR REVIEW REQUESTED: " + "a" * 400) == "a" * 300
        assert f("OPERATOR REVIEW REQUESTED:") == "(no summary given)"
        assert f("OPERATOR REVIEW REQUESTED:   \n") == "(no summary given)"
        assert f("nothing to see here") is None
        assert f("") is None


class TestRunMilestoneFlow:
    async def test_clean_run_commits_and_completes(self, rm):
        status, detail = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert detail == {}
        assert len(rm.commit_calls) == 1 and len(rm.gate_calls) == 1
        assert f"MILESTONE 3 committed: {M26_SUBJECT}" in _msgs(rm, logging.INFO)
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {M26_SUBJECT})" in _msgs(rm, logging.INFO)
        assert rm.commit_calls[0] == (rm.project, 3, rm.milestone_path, rm.logger)
        assert rm.gate_calls[0] == (rm.project, 3)

    async def test_phase1_failure(self, rm):
        rm.queue((3, "", "boom"))
        status, detail = await rm.run()
        assert status == MilestoneStatus.PHASE1_FAILED
        assert detail == {"phase": 1, "returncode": 3}
        assert len(rm.cli_calls) == 1
        assert rm.commit_calls == [] and rm.intent_calls == []
        assert (
            "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'"
            in _msgs(rm, logging.ERROR)
        )

    async def test_phase2_failure(self, rm):
        rm.queue((0, "", ""), (5, "", "bad"))
        status, detail = await rm.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail == {"phase": 2, "returncode": 5}
        assert rm.commit_calls == [] and rm.gate_calls == []
        assert (
            "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'"
            in _msgs(rm, logging.ERROR)
        )

    async def test_phase1_stderr_tail_is_bounded(self, rm):
        rm.queue((4, "", "x" * 400 + "y" * 500))
        await rm.run()
        assert f"MILESTONE 3 Phase 1 FAILED with exit code 4. stderr_tail={'y' * 500!r}" in _msgs(
            rm, logging.ERROR
        )

    async def test_phase2_timeout_payload(self, rm):
        rm.queue((0, "", ""), asyncio.TimeoutError())
        status, detail = await rm.run()
        assert status == MilestoneStatus.TIMEOUT
        assert detail == {"phase": 2, "returncode": None, "timed_out": True}
        assert rm.commit_calls == []

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, rm, phase):
        rm.queue(*([(0, "", "")] * (phase - 1)), asyncio.TimeoutError())
        status, detail = await rm.run(timeout=7)
        assert status == MilestoneStatus.TIMEOUT
        assert detail == {"phase": phase, "returncode": None, "timed_out": True}
        errors = _msgs(rm, logging.ERROR)
        assert any(
            e.startswith(f"MILESTONE 3 Phase {phase} TIMEOUT after ") and e.endswith("(limit=7s)")
            for e in errors
        )
        assert not [m for m in _msgs(rm) if f"Phase {phase} " in m and "exit_code=" in m]

    async def test_phase_exit_code_and_duration_lines(self, rm):
        await rm.run()
        infos = _msgs(rm, logging.INFO)
        for p in (1, 2):
            lines = [m for m in infos if m.startswith(f"MILESTONE 3 Phase {p} exit_code=0 duration=")]
            assert len(lines) == 1
        phase1_line = [m for m in infos if "Phase 1 exit_code" in m][0]
        assert phase1_line.endswith("stdout_tail='p1 out' stderr_tail=''")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_still_emits_the_result_line(self, rm, phase):
        rm.queue(*([(0, "", "")] * (phase - 1)), (3, "out", "boom"))
        await rm.run()
        lines = [m for m in _msgs(rm) if m.startswith(f"MILESTONE 3 Phase {phase} exit_code=3")]
        assert len(lines) == 1
        assert lines[0].endswith("stdout_tail='out' stderr_tail='boom'")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_pause_emits_the_result_line_and_attributes_phase(self, rm, phase):
        rm.queue(*([(0, "", "")] * (phase - 1)), (1, "usage limit reached", ""))
        status, detail = await rm.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert detail == {"phase": phase, "returncode": 1, "reason": "usage_limit_pause"}
        lines = [m for m in _msgs(rm) if m.startswith(f"MILESTONE 3 Phase {phase} exit_code=1")]
        assert len(lines) == 1 and "stdout_tail='usage limit reached'" in lines[0]
        assert len(rm.cli_calls) == phase
        assert rm.commit_calls == []

    async def test_phase1_pause_detail_attribution(self, rm):
        rm.queue((1, "usage limit reached", ""))
        status, detail = await rm.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(rm.cli_calls) == 1

    async def test_phase2_pause_detail_attribution(self, rm):
        rm.queue((0, "", ""), (1, "usage limit reached", ""))
        status, detail = await rm.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert detail["phase"] == 2 and detail["reason"] == "usage_limit_pause"
        assert detail["returncode"] == 1 and "timed_out" not in detail

    async def test_git_commit_failure_ends_milestone(self, rm):
        rm.commit_result = (1, M26_SUBJECT)
        status, detail = await rm.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": M26_SUBJECT,
        }
        assert rm.gate_calls == []
        assert (
            f"MILESTONE 3 commit FAILED with exit code 1 (subject {M26_SUBJECT!r}). Cursor not advanced."
            in _msgs(rm, logging.ERROR)
        )

    async def test_written_subject_absent_on_complete(self, rm):
        status, detail = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert "written_subject" not in detail

    async def test_canonical_commit_gate_failure_detail(self, rm):
        rm.queue((0, "", ""), (0, "done\nOPERATOR REVIEW REQUESTED: look here\n", ""))
        rm.gate_result = (False, "chore: something else")
        status, detail = await rm.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail.pop("operator_review") == "look here"
        assert detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": M26_SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "chore: something else",
        }
        assert (
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: chore: something else\n"
            "Cursor not advanced."
        ) in _msgs(rm, logging.ERROR)

    async def test_phase1_sentinel_is_ignored(self, rm):
        rm.queue((0, "OPERATOR REVIEW REQUESTED: nope", ""), (0, "fine", ""))
        status, detail = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert "operator_review" not in detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, rm):
        rm.queue((0, "", ""), (0, "ok\nOPERATOR REVIEW REQUESTED: check seam\n", ""))
        status, detail = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert detail == {"operator_review": "check seam"}
        assert len(rm.commit_calls) == 1 and len(rm.gate_calls) == 1
        assert "MILESTONE 3 Phase 2 requested operator review: check seam" in _msgs(
            rm, logging.WARNING
        )

    async def test_no_phase3_executed(self, rm):
        status, detail = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert len(rm.cli_calls) == 2
        assert not [k for k in detail if k.startswith("phase_3")]
        assert rm.order[-2:] == ["commit", "gate"]


class TestRunMilestoneSeams:
    @pytest.mark.parametrize(
        "kwargs, expected",
        [
            ({"effort": "high", "phase1_effort": "medium"}, ["medium", "high"]),
            ({"effort": "low"}, ["low", "low"]),
            ({}, [None, None]),
        ],
    )
    async def test_effort_parameter_threading(self, rm, kwargs, expected):
        await rm.run(**kwargs)
        assert [c["effort"] for c in rm.cli_calls] == expected
        want = f"MILESTONE 3 Phase 1 model=run-model effort={expected[0] or 'default'}"
        assert want in _msgs(rm, logging.INFO)

    async def test_dispatch_line_is_logged_before_a_phase1_timeout(self, rm):
        rm.queue(asyncio.TimeoutError())
        status, _ = await rm.run()
        assert status == MilestoneStatus.TIMEOUT
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in _msgs(rm, logging.INFO)

    @pytest.mark.parametrize(
        "kwargs, expected",
        [
            ({"phase1_model_map": {2: "sonnet"}}, ["sonnet", "run-model"]),
            ({"phase1_model": "haiku"}, ["haiku", "run-model"]),
            ({}, ["run-model", "run-model"]),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(self, rm, kwargs, expected):
        await rm.run(milestone_number=2, **kwargs)
        assert [c["model"] for c in rm.cli_calls] == expected
        assert f"MILESTONE 2 Phase 1 model={expected[0]} effort=default" in _msgs(rm, logging.INFO)

    async def test_every_phase_pins_project_path_as_cwd(self, rm):
        await rm.run()
        assert len(rm.cli_calls) == 2
        for call in rm.cli_calls:
            assert call["project_path"] == str(rm.project)
            assert isinstance(call["project_path"], str)
            assert call["timeout"] == 7

    async def test_both_phases_receive_the_target_persona_path(self, rm):
        await rm.run()
        expected = str(Path(rm.project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in rm.cli_calls] == [expected, expected]

    async def test_logs_go_through_the_callers_logger(self, rm):
        await rm.run()
        assert _caller_records(rm)
        assert not [
            r for r in rm.caplog.records
            if r.name == foreman.__name__ and r.getMessage().startswith("MILESTONE 3")
        ]

    async def test_phase2_prompt_carries_phase1_stdout_not_stderr(self, rm):
        rm.queue((0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), (0, "", ""))
        await rm.run()
        prompt = rm.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt
        assert "PHASE1-STDERR-MARK" not in prompt

    async def test_phase1_duration_reaches_the_phase2_prompt(self, rm, monkeypatch):
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        rm.cli_delay = 0.2
        await rm.run()
        prompt = rm.cli_calls[1]["prompt"]
        assert "NOTE: Phase 1 took" in prompt
        assert "Phase 1 completed in 0.0s" not in prompt

    async def test_intent_to_add_runs_between_the_phases(self, rm):
        status, _ = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert rm.intent_calls == [(rm.project, rm.logger)]
        assert rm.order[:3] == ["cli1", "intent", "cli2"]

    async def test_intent_to_add_skipped_after_failed_timed_out_or_paused_phase1(self, rm):
        for first in ((3, "", "boom"), asyncio.TimeoutError(), (1, "usage limit reached", "")):
            rm.queue(first)
            await rm.run()
        assert rm.intent_calls == []

    async def test_intent_to_add_exception_is_non_fatal(self, rm):
        rm.intent_exc = RuntimeError("x")
        status, _ = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert len(rm.cli_calls) == 2 and len(rm.commit_calls) == 1
        assert _msgs(rm, logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing"
        ]

    async def test_intent_to_add_cancellation_propagates(self, rm):
        rm.intent_exc = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await rm.run()
        assert len(rm.cli_calls) == 1

    async def test_complete_leaves_project_state_untouched(self, rm):
        before = sorted(p.relative_to(rm.project) for p in rm.project.rglob("*"))
        status, _ = await rm.run()
        assert status == MilestoneStatus.COMPLETE
        assert sorted(p.relative_to(rm.project) for p in rm.project.rglob("*")) == before
        assert not (rm.project / ".ai" / "foreman_session.log").exists()
        assert not (rm.project / ".ai" / "foreman_state.json").exists()


# ---------------------------------------------------------------------------
# M27 — `run_foreman` through the REAL `_run_milestone` body, plus the four
# signature-introspection detectors. Only leaf dependencies are patched: the CLI,
# the recovery config and the git helpers. The repository is a real file-backed
# ThreadRepository under tmp_path (single writer, closed by run_foreman).
# ---------------------------------------------------------------------------

class _LoopHarness:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.project: Path | None = None
        self.results: list = []
        self.cli_calls: list[dict] = []
        self.seam: list[tuple] = []
        self.amends: list[tuple] = []
        self.db_path = tmp_path / "data" / "threads.db"

    def make(self, numbers=(1,)) -> Path:
        self.project = _make_project(self.root, numbers)
        return self.project

    def queue(self, *results):
        self.results = list(results)

    async def run(self, thread_id: str = TID, **kwargs) -> int:
        if self.project is None:
            self.make()
        return await foreman.run_foreman(thread_id, "proj", **kwargs)

    def events(self, thread_id: str = TID) -> list[dict]:
        return _events(self.project, thread_id)

    def last_end(self) -> dict:
        return [e for e in self.events() if e["event_type"] == "MILESTONE_END"][-1]

    def start_events(self) -> list[dict]:
        return [e for e in self.events() if e["event_type"] == "MILESTONE_START"]

    async def read_thread(self, thread_id: str = TID):
        repo = persistence.ThreadRepository(db_path=str(self.db_path))
        try:
            return await repo.read(thread_id)
        finally:
            await repo.close()


@pytest.fixture
def lp(tmp_path, monkeypatch, caplog):
    h = _LoopHarness(tmp_path)
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    monkeypatch.setattr(
        foreman.config_loader,
        "get_recovery_config",
        lambda: foreman.config_loader.RecoveryConfig(
            api_retry_max=0, api_retry_base_delay_seconds=0, usage_limit_wait_cap_minutes=0
        ),
    )

    async def fake_cli(**kwargs):
        h.cli_calls.append(kwargs)
        return h.results.pop(0) if h.results else (0, "ok", "")

    async def fake_intent(project_path, logger):
        return 0

    async def fake_commit(project_path, milestone_number, milestone_path, logger):
        return (0, f"feat: MILESTONE_{milestone_number}")

    async def fake_gate(project_path, milestone_number):
        return (True, f"feat: MILESTONE_{milestone_number}")

    async def fake_amend(project_path, logger):
        h.amends.append((project_path, logger))
        return 0

    real_run_milestone = foreman._run_milestone

    async def spy(*args, **kwargs):
        h.seam.append((args, kwargs))
        return await real_run_milestone(*args, **kwargs)

    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
    monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
    monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
    monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
    monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
    monkeypatch.setattr(foreman, "_run_milestone", spy)
    h.caplog = caplog
    return h


class TestSignatureDetectors:
    def test_invoke_with_recovery_signature(self):
        params = inspect.signature(foreman._invoke_with_recovery).parameters
        assert list(params) == [
            "prompt", "project_path", "milestone_number", "phase", "model", "timeout",
            "recovery", "effort",
        ]
        assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert all(
            p.kind is inspect.Parameter.KEYWORD_ONLY for n, p in params.items() if n != "prompt"
        )
        assert "logger" not in params

    def test_run_git_amend_signature(self):
        sig = inspect.signature(foreman._run_git_amend)
        assert list(sig.parameters) == ["project_path", "logger"]
        assert sig.return_annotation is int

    def test_foreman_logger_identity(self):
        assert foreman.logger.name == foreman.__name__

    def test_run_milestone_signature(self):
        params = inspect.signature(foreman._run_milestone).parameters
        assert list(params) == [
            "milestone_number", "milestone_path", "thread_id", "project_path", "model",
            "phase1_model", "phase1_model_map", "container_name", "timeout", "logger",
            "detail", "effort", "phase1_effort",
        ]
        for name in ("effort", "phase1_effort"):
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert params[name].default is None


class TestReadMissPersistence:
    async def test_read_miss_row_survives_in_a_second_connection(self, lp, monkeypatch):
        lp.make()
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: lp.root)
        assert not lp.db_path.exists()
        assert await lp.run() == 0
        repo2 = persistence.ThreadRepository(db_path=str(lp.db_path))
        try:
            assert await repo2.read(TID) is not None
        finally:
            await repo2.close()

    async def test_upper_case_uuid_is_stored_canonical_and_not_reseeded(self, lp, monkeypatch):
        lp.make()
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: lp.root)
        assert await lp.run(thread_id=TID_UPPER) == 0
        repo2 = persistence.ThreadRepository(db_path=str(lp.db_path))
        try:
            assert await repo2.read(TID) is not None
            assert await repo2.read(TID_UPPER) is None
        finally:
            await repo2.close()

        lp.caplog.clear()
        assert await lp.run(thread_id=TID_UPPER) == 0
        assert not [r for r in lp.caplog.records if "not found" in r.getMessage()]
        async with aiosqlite.connect(str(lp.db_path)) as conn:
            async with conn.execute("SELECT uuid FROM threads") as cur:
                assert [row[0] for row in await cur.fetchall()] == [TID]


class TestTimeoutPropagation:
    async def test_timeout_reaches_invoke_claude_cli(self, lp):
        assert await lp.run(timeout=42) == 0
        assert len(lp.cli_calls) == 2
        assert [c["timeout"] for c in lp.cli_calls] == [42, 42]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, lp, monkeypatch):
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_model", lambda: "configured-model"
        )
        assert await lp.run() == 0
        assert [c["model"] for c in lp.cli_calls] == ["configured-model", "configured-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, lp):
        lp.make((1, 2))
        lp.queue((0, "p1", ""), (0, "p2", ""), (9, "", "err"))
        assert await lp.run() == 1
        end = lp.last_end()
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        thread = await lp.read_thread()
        assert thread is not None and thread.status == "phase1_failed"

    async def test_phase2_pause_through_the_loop(self, lp):
        lp.queue((0, "p1", ""), (1, "usage limit reached", ""))
        assert await lp.run() == 2
        end = lp.last_end()
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert lp.amends == []

    async def test_green_milestone_runs_two_phases_and_no_phase3(self, lp):
        assert await lp.run() == 0
        assert len(lp.cli_calls) == 2
        end = lp.last_end()
        assert end["status"] == "complete"
        assert not [k for k in end if k.startswith("phase_3")]
        assert _state(lp.project)["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure(self, lp, monkeypatch):
        monkeypatch.setattr(
            foreman, "_verify_canonical_commit", AsyncMock(return_value=(False, "chore: wrong"))
        )
        assert await lp.run() == 1
        assert not (lp.project / ".ai" / "foreman_state.json").exists()
        end = lp.last_end()
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "chore: wrong"
        errors = [
            r.getMessage() for r in lp.caplog.records
            if r.name == foreman.__name__ and r.levelno == logging.ERROR
        ]
        assert any(
            "PHASE 2 COMPLETION CHECK: FAILED" in m and "Cursor not advanced." in m
            for m in errors
        )
        assert lp.amends == []

    async def test_completed_milestone_amends_once_with_the_module_logger(self, lp):
        assert await lp.run() == 0
        assert len(lp.amends) == 1
        assert lp.amends[0][0] == lp.project
        assert lp.amends[0][1] is foreman.logger


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, lp):
        project = lp.make()
        rc = await lp.run(
            timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"}, phase1_effort="low"
        )
        assert rc == 0
        assert len(lp.seam) == 1
        args, kwargs = lp.seam[0]
        assert len(args) == 11
        assert args[:10] == (
            1, project / ".ai" / "milestones" / "MILESTONE_1.md", TID, project, "cfg-model",
            "p1", {1: "mapped"}, "proj-delta-1", 99, foreman.logger,
        )
        assert isinstance(args[10], dict)
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, lp):
        lp.make((4,))
        lp.queue((0, "", ""), (7, "", "bad"))
        assert await lp.run() == 1
        events = lp.events()
        assert len(events) == 2
        start, end = events
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "proj-delta-1"
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == "cfg-model"
        assert "effort" in start and "phase1_effort" in start
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)
        assert len(lp.seam) == 1

    async def test_effort_resolution_through_the_loop(self, lp, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        assert await lp.run(phase1_effort="low") == 0
        start = lp.start_events()[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        assert lp.seam[0][1] == {"effort": "xhigh", "phase1_effort": "low"}
        assert [c["effort"] for c in lp.cli_calls] == ["low", "xhigh"]

    async def test_start_payload_carries_resolved_values(self, lp, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        assert await lp.run(model="run-model") == 0
        start = lp.start_events()[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "run-model"
        assert start["model"] == "run-model"
