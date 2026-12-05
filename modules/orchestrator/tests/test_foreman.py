"""Tests for the Foreman engine core (M22): scaffold, discovery, state, and the loop."""

import json
import logging
import os
import uuid
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    MilestoneStatus,
    _read_cursor,
    _read_operator_review,
    _read_state,
    _resolve_project_root,
    _write_state,
    discover_milestones,
    resolve_phase1_effort,
    resolve_phase1_model,
    run_foreman,
)

# A UUID WITH hex letters: its upper-case form differs from the canonical one.
CANON = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UPPER = CANON.upper()
assert UPPER != CANON


# --------------------------------------------------------------------------- helpers


class FakeRepo(foreman.persistence.ThreadRepository):
    """In-memory repository that records db_path, creates, updates and close."""

    instances: list = []
    seeds: list = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(db_path=":memory:")
        self.requested_db_path = db_path
        self.closed = False
        self.created: list[str | None] = []
        self.statuses: list[str] = []
        FakeRepo.instances.append(self)

    async def _get_connection(self):
        fresh = self._connection is None
        conn = await super()._get_connection()
        if fresh:
            for seed in FakeRepo.seeds:
                await conn.execute(
                    "INSERT INTO threads (uuid, status, created_at, updated_at) "
                    "VALUES (?, 'pending', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
                    (seed,),
                )
            await conn.commit()
        return conn

    async def create(self, uuid=None):
        self.created.append(uuid)
        return await super().create(uuid=uuid)

    async def update(self, thread):
        self.statuses.append(thread.status)
        return await super().update(thread)

    async def close(self):
        self.closed = True
        await super().close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A framework root at tmp_path, fake repository, and faked config defaults."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    FakeRepo.instances = []
    FakeRepo.seeds = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", FakeRepo)
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "m-default")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    return tmp_path


def make_project(root: Path, numbers=(1,), name="proj") -> Path:
    project = root / "data" / name
    milestones = project / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for n in numbers:
        (milestones / f"MILESTONE_{n}.md").write_text(f"# {n}\n")
    return project


def state_path(project: Path) -> Path:
    return project / ".ai" / "foreman_state.json"


def events(project: Path, thread: str = CANON) -> list[dict]:
    path = project / ".claude" / f"{thread}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class Seam:
    """Fake _run_milestone: scripted statuses/details, recording calls."""

    def __init__(self, statuses=None, details=None):
        self.statuses = statuses or {}
        self.details = details or {}
        self.calls: list[tuple] = []
        self.kwargs: list[dict] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        self.kwargs.append(kwargs)
        n = args[0]
        args[10].update(self.details.get(n, {}))
        return self.statuses.get(n, MilestoneStatus.COMPLETE)


class Amend:
    def __init__(self, rc=0, exc=None):
        self.rc = rc
        self.exc = exc
        self.calls: list[Path] = []

    async def __call__(self, project_path, logger):
        self.calls.append(project_path)
        if self.exc is not None:
            raise self.exc
        return self.rc


def install(monkeypatch, seam=None, amend=None):
    seam = seam or Seam()
    amend = amend or Amend()
    monkeypatch.setattr(foreman, "_run_milestone", seam)
    monkeypatch.setattr(foreman, "_run_git_amend", amend)
    return seam, amend


# --------------------------------------------------------------------------- enum


def test_milestone_status_members():
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert MilestoneStatus.COMPLETE == "complete"
    assert MilestoneStatus.TIMEOUT == "timeout"
    assert len(MilestoneStatus) == 5
    assert "PHASE3_PENDING" not in MilestoneStatus.__members__


# --------------------------------------------------------------------------- project root


class TestResolveProjectRoot:
    def test_env_var_precedence(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "x"))
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert _resolve_project_root() == tmp_path / "x"

    def test_empty_env_is_ignored(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert _resolve_project_root() == Path("/app")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert _resolve_project_root() == Path.cwd() == tmp_path.resolve()

    def test_app_container_tier(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert _resolve_project_root() == Path("/app")
        assert Path.cwd() != Path("/app")

    def test_cwd_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert _resolve_project_root() == Path.cwd()
        assert _resolve_project_root() == tmp_path.resolve()


# --------------------------------------------------------------------------- resolvers


class TestResolvePhase1Model:
    def test_precedence_ladder(self):
        m = {2: "per-ms", "default": "map-default"}
        assert resolve_phase1_model(2, "p1", m, "model") == "per-ms"
        assert resolve_phase1_model(3, "p1", m, "model") == "map-default"
        assert resolve_phase1_model(3, "p1", {2: "per-ms"}, "model") == "p1"
        assert resolve_phase1_model(3, "p1", None, "model") == "p1"
        assert resolve_phase1_model(3, None, None, "model") == "model"
        assert resolve_phase1_model(3, None, {}, None) is None

    def test_none_in_map_falls_through(self):
        assert resolve_phase1_model(5, None, {5: None, "default": None}, "m") == "m"
        assert resolve_phase1_model(5, "p1", {5: None, "default": "d"}, "m") == "d"
        assert resolve_phase1_model(5, "p1", {5: None, "default": None}, "m") == "p1"

    def test_no_coercion(self):
        assert resolve_phase1_model(1, None, {"1": "x"}, "m") == "m"
        assert resolve_phase1_model(1, None, {1: "x"}, "m") == "x"


class TestResolvePhase1Effort:
    def test_resolution(self):
        assert resolve_phase1_effort("medium", "high") == "medium"
        assert resolve_phase1_effort(None, "high") == "high"
        assert resolve_phase1_effort(None, None) is None


# --------------------------------------------------------------------------- discovery


class TestDiscoverMilestones:
    def test_discovery_exact_regex_and_sort(self, tmp_path):
        d = tmp_path / "milestones"
        d.mkdir()
        for name in (
            "MILESTONE_3.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
        ):
            (d / name).write_text("x")
        assert discover_milestones(d) == [(3, d / "MILESTONE_3.md")]

    def test_numeric_sort(self, tmp_path):
        d = tmp_path / "milestones"
        d.mkdir()
        for n in (10, 2, 1):
            (d / f"MILESTONE_{n}.md").write_text("x")
        assert [n for n, _ in discover_milestones(d)] == [1, 2, 10]

    def _three(self, tmp_path):
        project = make_project(tmp_path, (1, 2, 3))
        return project, project / ".ai" / "milestones"

    def test_cursor_filtering(self, tmp_path):
        project, d = self._three(tmp_path)
        _write_state(project, {"last_processed_milestone": 2})
        assert discover_milestones(d, project_path=project) == [(3, d / "MILESTONE_3.md")]

    def test_string_cursor_ignored(self, tmp_path):
        project, d = self._three(tmp_path)
        _write_state(project, {"last_processed_milestone": "2"})
        assert [n for n, _ in discover_milestones(d, project_path=project)] == [1, 2, 3]

    def test_missing_state_file_returns_all(self, tmp_path):
        project, d = self._three(tmp_path)
        assert not state_path(project).exists()
        assert [n for n, _ in discover_milestones(d, project_path=project)] == [1, 2, 3]


# --------------------------------------------------------------------------- state


class TestStateFileWrites:
    def test_round_trip_creates_directory(self, tmp_path):
        project = tmp_path / "p"
        project.mkdir()
        _write_state(project, {"a": 1})
        assert _read_state(project) == {"a": 1}

    def test_a_failed_replace_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
        project = tmp_path / "p"
        project.mkdir()
        _write_state(project, {"last_processed_milestone": 1})

        def boom(src, dst):
            raise OSError("replace failed")

        with monkeypatch.context() as m:
            m.setattr(foreman.os, "replace", boom)
            with pytest.raises(OSError):
                _write_state(project, {"last_processed_milestone": 2})
        assert _read_cursor(project) == 1

        _write_state(project, {"last_processed_milestone": 3})
        assert _read_cursor(project) == 3
        assert sorted(p.name for p in (project / ".ai").iterdir()) == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        project = tmp_path / "p"
        project.mkdir()
        _write_state(project, {"last_processed_milestone": True})
        assert _read_cursor(project) is None
        _write_state(project, {"operator_review": {"milestone": False}})
        assert _read_operator_review(project) is None
        _write_state(project, {"operator_review": {"milestone": 2, "summary": "s"}})
        assert _read_operator_review(project) == {"milestone": 2, "summary": "s"}
        _write_state(project, {"operator_review": "nope"})
        assert _read_operator_review(project) is None

    def test_non_dict_state_reads_empty(self, tmp_path):
        project = tmp_path / "p"
        (project / ".ai").mkdir(parents=True)
        state_path(project).write_text("[1, 2]")
        assert _read_state(project) == {}
        assert _read_cursor(project) is None

    def test_invalid_json_propagates(self, tmp_path):
        project = tmp_path / "p"
        (project / ".ai").mkdir(parents=True)
        state_path(project).write_text("{not json")
        with pytest.raises(json.JSONDecodeError):
            _read_state(project)
        with pytest.raises(json.JSONDecodeError):
            _read_cursor(project)


# --------------------------------------------------------------------------- run_foreman


class TestRunForemanEmptyList:
    async def test_empty_milestone_list_prints_and_exits_zero(self, env, monkeypatch, capsys):
        project = make_project(env, (1,))
        monkeypatch.setattr(foreman, "discover_milestones", lambda *a, **k: [])
        seam, amend = install(monkeypatch)
        assert await run_foreman(CANON, "proj") == 0
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert seam.calls == [] and amend.calls == []
        assert FakeRepo.instances[0].closed
        assert not (project / ".claude").exists()


class TestRunForemanValidationAndPaths:
    async def test_missing_project_directory_raises(self, env, monkeypatch):
        install(monkeypatch)
        with pytest.raises(FileNotFoundError, match="project directory not found"):
            await run_foreman(CANON, "nope")

    async def test_missing_milestones_directory_raises(self, env, monkeypatch):
        (env / "data" / "proj").mkdir(parents=True)
        install(monkeypatch)
        with pytest.raises(FileNotFoundError, match="milestones directory not found"):
            await run_foreman(CANON, "proj")

    async def test_invalid_thread_id_raises(self, env, monkeypatch):
        make_project(env)
        install(monkeypatch)
        with pytest.raises(ValueError):
            await run_foreman("not-a-uuid", "proj")

    async def test_database_sits_at_framework_root(self, env, monkeypatch):
        make_project(env)
        install(monkeypatch)
        assert await run_foreman(CANON, "proj") == 0
        repo = FakeRepo.instances[0]
        assert repo.requested_db_path == str((env / "data" / "threads.db").absolute())
        assert repo.closed

    async def test_repo_closed_when_milestone_raises(self, env, monkeypatch):
        make_project(env)

        async def boom(*a, **k):
            raise RuntimeError("seam blew up")

        monkeypatch.setattr(foreman, "_run_milestone", boom)
        monkeypatch.setattr(foreman, "_run_git_amend", Amend())
        with pytest.raises(RuntimeError, match="seam blew up"):
            await run_foreman(CANON, "proj")
        assert FakeRepo.instances[0].closed

    async def test_start_and_end_payloads_are_flat(self, env, monkeypatch):
        project = make_project(env, (7,))
        install(monkeypatch)
        assert await run_foreman(
            CANON, "proj", model="mm", phase1_model="p1", phase1_model_map={7: "seven"},
            effort="high", phase1_effort="low",
        ) == 0
        start, end = events(project)
        assert start["event_type"] == "MILESTONE_START"
        assert end["event_type"] == "MILESTONE_END"
        for ev in (start, end):
            assert ev["milestone_index"] == 7
            assert ev["milestone_name"] == "MILESTONE_7"
            assert "payload" not in ev
        assert start["container"] == "proj-delta-1"
        assert start["model"] == "mm"
        assert start["phase1_model"] == "seven"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert end["status"] == "complete"
        assert isinstance(end["duration_seconds"], float)
        assert end["duration_seconds"] == round(end["duration_seconds"], 2)
        for forbidden in ("phase", "returncode", "reason"):
            assert forbidden not in end

    async def test_defaults_resolved_from_config(self, env, monkeypatch):
        project = make_project(env)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "medium")
        seam, _ = install(monkeypatch)
        await run_foreman(CANON, "proj")
        start = events(project)[0]
        assert start["model"] == "m-default"
        assert start["effort"] == "medium"
        assert start["phase1_model"] == "m-default"
        assert start["phase1_effort"] == "medium"
        assert seam.kwargs[0] == {"effort": "medium", "phase1_effort": None}

    async def test_none_effort_survives(self, env, monkeypatch):
        project = make_project(env)
        install(monkeypatch)
        await run_foreman(CANON, "proj")
        start = events(project)[0]
        assert start["effort"] is None and start["phase1_effort"] is None

    async def test_events_land_in_the_thread_rows_uuid_file(self, env, monkeypatch):
        project = make_project(env)
        install(monkeypatch)
        await run_foreman(UPPER, "proj")
        assert (project / ".claude" / f"{CANON}.jsonl").is_file()
        assert not (project / ".claude" / f"{UPPER}.jsonl").exists()
        assert all(e["thread_id"] == CANON for e in events(project))

    async def test_seam_receives_canonical_uuid(self, env, monkeypatch):
        make_project(env)
        seam, _ = install(monkeypatch)
        await run_foreman(UPPER, "proj")
        assert seam.calls[0][2] == str(uuid.UUID(UPPER)) == CANON
        assert seam.calls[0][2] != UPPER
        # the logger handed to the seam is the module logger
        assert seam.calls[0][9] is foreman.logger

    async def test_read_thread_by_canonical_uuid(self, env, monkeypatch, caplog):
        make_project(env)
        FakeRepo.seeds = [CANON]
        install(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await run_foreman(UPPER, "proj") == 0
        repo = FakeRepo.instances[0]
        assert repo.created == []
        assert not [r for r in caplog.records if "not found" in r.getMessage()]
        assert repo.statuses == ["complete"]

    async def test_read_miss_inserts_with_warning(self, env, monkeypatch, caplog):
        make_project(env)
        install(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        repo = FakeRepo.instances[0]
        assert repo.created == [CANON]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            m.startswith(f"thread {CANON} not found in ") and "seeding a new row" in m for m in msgs
        )
        assert repo.statuses == ["complete"]


class TestRunForemanLoop:
    async def test_processes_all_in_ascending_order(self, env, monkeypatch):
        project = make_project(env, (3, 1, 2))
        seam, amend = install(monkeypatch)
        assert await run_foreman(CANON, "proj") == 0
        assert [c[0] for c in seam.calls] == [1, 2, 3]
        assert len(amend.calls) == 3
        assert _read_cursor(project) == 3
        assert [e["event_type"] for e in events(project)] == ["MILESTONE_START", "MILESTONE_END"] * 3

    async def test_detail_is_spread_into_end_payload(self, env, monkeypatch):
        project = make_project(env)
        install(
            monkeypatch,
            Seam(
                {1: MilestoneStatus.PHASE1_FAILED},
                {1: {"phase": 1, "returncode": 4}},
            ),
        )
        assert await run_foreman(CANON, "proj") == 1
        end = events(project)[1]
        assert end["phase"] == 1 and end["returncode"] == 4
        assert end["status"] == "phase1_failed"

    async def test_duration_is_per_milestone_not_cumulative(self, env, monkeypatch):
        import asyncio

        project = make_project(env, (1, 2, 3))

        async def seam(*a, **k):
            await asyncio.sleep(0.05 if a[0] == 1 else 0)
            return MilestoneStatus.COMPLETE

        monkeypatch.setattr(foreman, "_run_milestone", seam)
        monkeypatch.setattr(foreman, "_run_git_amend", Amend())
        await run_foreman(CANON, "proj")
        ends = [e for e in events(project) if e["event_type"] == "MILESTONE_END"]
        assert ends[0]["duration_seconds"] >= 0.05
        # a run-scoped timer would make milestone 3's duration include milestone 1's sleep
        assert ends[2]["duration_seconds"] < 0.05


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_returns_one(self, env, monkeypatch, status):
        project = make_project(env, (1, 2))
        seam, amend = install(monkeypatch, Seam({1: status}))
        assert await run_foreman(CANON, "proj") == 1
        assert [c[0] for c in seam.calls] == [1]
        assert not state_path(project).exists()
        assert amend.calls == []
        repo = FakeRepo.instances[0]
        assert repo.statuses == [status.value]
        assert repo.closed


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, env, monkeypatch):
        project = make_project(env, (1, 2))
        seam, amend = install(monkeypatch, Seam({1: MilestoneStatus.PAUSED_USAGE_LIMIT}))
        assert await run_foreman(CANON, "proj") == 2
        assert [c[0] for c in seam.calls] == [1]
        assert not state_path(project).exists()
        assert _read_cursor(project) is None
        assert amend.calls == []
        assert FakeRepo.instances[0].statuses == ["paused_usage_limit"]


class TestCursorAndAmendOrder:
    async def test_cursor_written_before_amend(self, env, monkeypatch):
        project = make_project(env, (1, 2))
        seen = []

        async def amend(project_path, logger):
            seen.append(json.loads(state_path(project_path).read_text())["last_processed_milestone"])
            return 0

        seam, _ = install(monkeypatch)
        monkeypatch.setattr(foreman, "_run_git_amend", amend)
        await run_foreman(CANON, "proj")
        assert seen == [1, 2]

    async def test_state_file_preserves_unrelated_keys(self, env, monkeypatch):
        project = make_project(env, (1, 2, 3))
        _write_state(project, {"custom_key": "preserved", "phase3_pending": 1})
        install(monkeypatch)
        assert await run_foreman(CANON, "proj") == 0
        state = _read_state(project)
        assert state["custom_key"] == "preserved"
        assert state["phase3_pending"] == 1
        assert state["last_processed_milestone"] == 3


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, env, monkeypatch, caplog):
        project = make_project(env, (1, 2))
        seam, amend = install(monkeypatch, amend=Amend(rc=7))
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        assert [c[0] for c in seam.calls] == [1, 2]
        assert len(amend.calls) == 2
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 exited 7 — continuing" in msgs
        assert _read_cursor(project) == 2

    async def test_exception_warns_and_continues(self, env, monkeypatch, caplog):
        project = make_project(env, (1, 2))
        err = RuntimeError("amend err")
        seam, amend = install(monkeypatch, amend=Amend(exc=err))
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        assert [c[0] for c in seam.calls] == [1, 2]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert f"commit amendment for milestone 2 raised {err!r} — continuing" in msgs
        assert _read_cursor(project) == 2
        assert FakeRepo.instances[0].statuses == ["complete", "complete"]


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, env, monkeypatch, caplog):
        project = make_project(env, (1, 2))
        seam, amend = install(
            monkeypatch, Seam(details={1: {"operator_review": "check this"}})
        )
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 2
        assert [c[0] for c in seam.calls] == [1]
        assert len(amend.calls) == 1
        state = _read_state(project)
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": "check this"}
        assert FakeRepo.instances[0].statuses[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].name == foreman.logger.name
        assert errors[0].getMessage() == (
            "===== FOREMAN PAUSED (operator review) — milestone 1 ===== check this. "
            "Milestone 1 is committed and the cursor advanced; "
            "read .ai/RETROSPECTIVE.md § \"Operator Review Requested\" for milestone 1, "
            "act, and re-run the Foreman to resume from milestone 2. ======"
        )

    async def test_unacknowledged_review_is_not_cleared(self, env, monkeypatch):
        project = make_project(env, (1,))
        seeded = {"operator_review": {"milestone": 1, "summary": "s"}}
        _write_state(project, seeded)
        before = state_path(project).read_text()
        install(monkeypatch, Seam({1: MilestoneStatus.PHASE1_FAILED}))
        assert await run_foreman(CANON, "proj") == 1
        assert state_path(project).read_text() == before
        assert _read_state(project) == seeded

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, env, monkeypatch, caplog, capsys
    ):
        project = make_project(env, (1, 2, 3))
        _write_state(
            project,
            {
                "last_processed_milestone": 3,
                "operator_review": {"milestone": 3, "summary": "s"},
                "custom_key": "kept",
            },
        )
        seam, _ = install(monkeypatch)
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        state = _read_state(project)
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 3 and state["custom_key"] == "kept"
        assert "Resuming past operator review requested at milestone 3" in [
            r.getMessage() for r in caplog.records
        ]
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert seam.calls == []


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(self, env, monkeypatch, caplog):
        project = make_project(env, (1, 2))
        _write_state(
            project,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        seam, amend = install(monkeypatch)
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        assert [c[0] for c in seam.calls] == [2]
        state = _read_state(project)
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 2
        assert "Resuming past operator review requested at milestone 1" in [
            r.getMessage() for r in caplog.records
        ]


# --------------------------------------------------------------------------- package exports


class TestPackageLazyExports:
    def test_lazy_exports_resolve(self):
        assert orchestrator.run_foreman is run_foreman
        assert orchestrator.discover_milestones is discover_milestones
        lazy = orchestrator._LAZY_IMPORTS
        assert lazy["run_foreman"] == "app.orchestrator.foreman"
        assert lazy["discover_milestones"] == "app.orchestrator.foreman"
        assert "log_event" in lazy and "init_project" in lazy
        assert all(not m.startswith(".") for m in lazy.values())
        assert {"run_foreman", "discover_milestones"} <= set(orchestrator.__all__)


# --------------------------------------------------------------------------- M26: _run_milestone


import asyncio  # noqa: E402
import re  # noqa: E402
from collections import namedtuple  # noqa: E402

from app.orchestrator.foreman import (  # noqa: E402
    _PHASE_LOG_TAIL_CHARS,
    _extract_operator_review,
    _run_milestone,
)

_Recovery = namedtuple(
    "_Recovery",
    ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"],
)
_OK = (0, "ok", "")
_USAGE_LIMIT = (1, "You've hit your session limit · resets 2pm (America/Merida)", "")
_SUBJECT = "feat: MILESTONE_3 - Example Title"


class MilestoneHarness:
    """Fake CLI, git helpers and recovery config around a direct _run_milestone call."""

    def __init__(self, monkeypatch, tmp_path, results=None, commit=(0, _SUBJECT), gate=(True, _SUBJECT),
                 intent_exc=None):
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.milestone_path = self.project / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n")
        self.results = list(results if results is not None else [_OK, _OK])
        self.cli_calls: list[dict] = []
        self.order: list[str] = []
        self.commit_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.intent_calls: list[tuple] = []
        self.commit = commit
        self.gate = gate
        self.logger = logging.getLogger("m26-test-logger")
        self.logger.setLevel(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = self.records.append  # type: ignore[method-assign]
        self.logger.addHandler(handler)
        self._handler = handler
        self.detail: dict = {}

        async def fake_cli(**kwargs):
            self.cli_calls.append(kwargs)
            self.order.append("cli")
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                item = await item(kwargs)
            return item

        async def fake_commit(project_path, n, milestone_path, logger):
            self.order.append("commit")
            self.commit_calls.append((project_path, n, milestone_path, logger))
            return self.commit

        async def fake_gate(project_path, n):
            self.order.append("gate")
            self.gate_calls.append((project_path, n))
            return self.gate

        async def fake_intent(project_path, logger):
            self.order.append("intent")
            self.intent_calls.append((project_path, logger))
            if intent_exc is not None:
                raise intent_exc
            return 0

        async def forbidden_amend(*a, **k):
            raise AssertionError("_run_milestone must not amend")

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
        monkeypatch.setattr(foreman, "_run_git_amend", forbidden_amend)
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config", lambda: _Recovery(0, 1, 1)
        )

    async def run(self, n=3, model="run-model", phase1_model=None, phase1_model_map=None,
                  timeout=77, effort=None, phase1_effort=None):
        try:
            return await _run_milestone(
                n,
                self.milestone_path,
                CANON,
                self.project,
                model,
                phase1_model,
                phase1_model_map,
                None,
                timeout,
                self.logger,
                self.detail,
                effort=effort,
                phase1_effort=phase1_effort,
            )
        finally:
            self.logger.removeHandler(self._handler)

    def messages(self, level=None) -> list[str]:
        return [r.getMessage() for r in self.records if level is None or r.levelno == level]


@pytest.fixture
def mh(monkeypatch, tmp_path):
    def make(**kwargs):
        return MilestoneHarness(monkeypatch, tmp_path, **kwargs)

    return make


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        sentinel = "OPERATOR REVIEW REQUESTED:"
        assert _extract_operator_review(f"{sentinel} foo") == "foo"
        assert _extract_operator_review(f"  {sentinel}   foo  \n") == "foo"
        assert _extract_operator_review(f"text\n  {sentinel} foo") == "foo"
        assert _extract_operator_review(f"**{sentinel}**") is None
        assert _extract_operator_review(f"`{sentinel} foo`") is None
        assert _extract_operator_review(f"{sentinel} first\nmid\n{sentinel} second\ntail") == "second"
        assert _extract_operator_review(f"{sentinel} " + "a" * 400) == "a" * 300
        assert _extract_operator_review(sentinel) == "(no summary given)"
        assert _extract_operator_review(f"{sentinel}   ") == "(no summary given)"
        assert _extract_operator_review("nothing here") is None
        assert _extract_operator_review("") is None


class TestRunMilestoneFlow:
    async def test_clean_run_commits_and_completes(self, mh):
        h = mh()
        assert await h.run() is MilestoneStatus.COMPLETE
        assert h.detail == {}
        assert len(h.commit_calls) == 1 and len(h.gate_calls) == 1
        assert h.commit_calls[0][3] is h.logger
        assert h.gate_calls[0] == (h.project, 3)
        assert f"MILESTONE 3 committed: {_SUBJECT}" in h.messages(logging.INFO)
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {_SUBJECT})" in h.messages(logging.INFO)
        assert h.order == ["cli", "intent", "cli", "commit", "gate"]

    async def test_no_phase3_executed(self, mh):
        h = mh()
        assert await h.run() is MilestoneStatus.COMPLETE
        assert len(h.cli_calls) == 2
        assert not [k for k in h.detail if k.startswith("phase_3")]

    async def test_written_subject_absent_on_complete(self, mh):
        h = mh()
        await h.run()
        assert "written_subject" not in h.detail

    async def test_phase1_failure(self, mh):
        h = mh(results=[(3, "", "boom")])
        assert await h.run() is MilestoneStatus.PHASE1_FAILED
        assert h.detail == {"phase": 1, "returncode": 3}
        assert len(h.cli_calls) == 1 and not h.commit_calls and not h.intent_calls
        assert "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'" in h.messages(
            logging.ERROR
        )

    async def test_phase1_failure_tail_is_bounded(self, mh):
        h = mh(results=[(4, "", "x" * 400 + "y" * 500)])
        await h.run()
        assert _PHASE_LOG_TAIL_CHARS == 500
        assert h.messages(logging.ERROR) == [
            f"MILESTONE 3 Phase 1 FAILED with exit code 4. stderr_tail={'y' * 500!r}"
        ]

    async def test_phase2_failure(self, mh):
        h = mh(results=[_OK, (5, "", "bad")])
        assert await h.run() is MilestoneStatus.PHASE2_FAILED
        assert h.detail == {"phase": 2, "returncode": 5}
        assert not h.commit_calls
        assert "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'" in h.messages(
            logging.ERROR
        )

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_logs_result_line(self, mh, phase):
        results = [(3, "out", "boom")] if phase == 1 else [_OK, (3, "out", "boom")]
        h = mh(results=results)
        await h.run()
        lines = [m for m in h.messages() if f"Phase {phase} exit_code=" in m]
        assert len(lines) == 1
        assert lines[0].startswith(f"MILESTONE 3 Phase {phase} exit_code=3 ")
        assert "stdout_tail='out'" in lines[0] and "stderr_tail='boom'" in lines[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_pause_logs_result_line_before_pause_check(self, mh, phase):
        results = [_USAGE_LIMIT] if phase == 1 else [_OK, _USAGE_LIMIT]
        h = mh(results=results)
        assert await h.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        lines = [m for m in h.messages() if f"Phase {phase} exit_code=" in m]
        assert len(lines) == 1
        assert f"MILESTONE 3 Phase {phase} exit_code=1 " in lines[0]
        assert f"stdout_tail={_USAGE_LIMIT[1]!r}" in lines[0]

    async def test_phase1_pause_detail_attribution(self, mh):
        h = mh(results=[_USAGE_LIMIT])
        assert await h.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert h.detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(h.cli_calls) == 1 and not h.intent_calls

    async def test_phase2_pause_detail_attribution(self, mh):
        h = mh(results=[_OK, _USAGE_LIMIT])
        assert await h.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert h.detail == {"phase": 2, "returncode": 1, "reason": "usage_limit_pause"}
        assert not h.commit_calls

    async def test_phase2_timeout_payload(self, mh):
        h = mh(results=[_OK, asyncio.TimeoutError()])
        assert await h.run() is MilestoneStatus.TIMEOUT
        assert h.detail == {"phase": 2, "returncode": None, "timed_out": True}
        assert not h.commit_calls

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, mh, phase):
        results = [asyncio.TimeoutError()] if phase == 1 else [_OK, asyncio.TimeoutError()]
        h = mh(results=results)
        assert await h.run(timeout=77) is MilestoneStatus.TIMEOUT
        assert h.detail == {"phase": phase, "returncode": None, "timed_out": True}
        errors = h.messages(logging.ERROR)
        assert len(errors) == 1
        assert re.fullmatch(
            rf"MILESTONE 3 Phase {phase} TIMEOUT after \d+\.\ds \(limit=77s\)", errors[0]
        )
        assert not [m for m in h.messages() if f"Phase {phase} exit_code=" in m]

    async def test_dispatch_line_survives_phase1_timeout(self, mh):
        h = mh(results=[asyncio.TimeoutError()])
        await h.run()
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in h.messages(logging.INFO)

    async def test_phase_exit_code_and_duration_lines(self, mh):
        h = mh()
        await h.run()
        for phase in (1, 2):
            lines = [m for m in h.messages(logging.INFO) if f"Phase {phase} exit_code=" in m]
            assert len(lines) == 1
            assert re.fullmatch(
                rf"MILESTONE 3 Phase {phase} exit_code=0 duration=\d+\.\ds "
                r"stdout_tail='ok' stderr_tail=''",
                lines[0],
            )

    async def test_git_commit_failure_ends_milestone(self, mh):
        h = mh(commit=(1, _SUBJECT))
        assert await h.run() is MilestoneStatus.PHASE2_FAILED
        assert h.detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": _SUBJECT,
        }
        assert not h.gate_calls
        assert (
            f"MILESTONE 3 commit FAILED with exit code 1 (subject {_SUBJECT!r}). Cursor not advanced."
            in h.messages(logging.ERROR)
        )

    async def test_canonical_commit_gate_failure_detail(self, mh):
        review = "OPERATOR REVIEW REQUESTED: look here"
        h = mh(results=[_OK, (0, f"done\n{review}\n", "")], gate=(False, "wip: something"))
        assert await h.run() is MilestoneStatus.PHASE2_FAILED
        assert h.detail.pop("operator_review") == "look here"
        assert h.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": _SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "wip: something",
        }
        assert h.messages(logging.ERROR) == [
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: wip: something\n"
            "Cursor not advanced."
        ]

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, mh):
        h = mh(results=[_OK, (0, "x\nOPERATOR REVIEW REQUESTED: check seam\n", "")])
        assert await h.run() is MilestoneStatus.COMPLETE
        assert h.detail == {"operator_review": "check seam"}
        assert len(h.commit_calls) == 1 and len(h.gate_calls) == 1
        assert h.messages(logging.WARNING) == [
            "MILESTONE 3 Phase 2 requested operator review: check seam"
        ]

    async def test_phase1_sentinel_is_ignored(self, mh):
        h = mh(results=[(0, "OPERATOR REVIEW REQUESTED: nope", ""), _OK])
        assert await h.run() is MilestoneStatus.COMPLETE
        assert "operator_review" not in h.detail
        assert h.messages(logging.WARNING) == []

    async def test_phase2_receives_phase1_stdout_and_duration(self, mh, monkeypatch):
        async def slow(kwargs):
            await asyncio.sleep(0.2)
            return (0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK")

        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        h = mh(results=[slow, _OK])
        await h.run()
        prompt = h.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt
        assert "PHASE1-STDERR-MARK" not in prompt
        assert "NOTE: Phase 1 took" in prompt
        assert "Phase 1 completed in 0.0s" not in prompt

    async def test_every_phase_pins_project_path_as_cwd(self, mh):
        h = mh()
        await h.run()
        assert len(h.cli_calls) == 2
        for call in h.cli_calls:
            assert call["project_path"] == str(h.project)
            assert isinstance(call["project_path"], str)
            assert call["timeout"] == 77

    async def test_both_phases_receive_the_target_persona_path(self, mh):
        h = mh()
        await h.run()
        expected = str(Path(h.project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in h.cli_calls] == [expected, expected]

    async def test_logs_through_the_passed_logger(self, mh, caplog):
        h = mh()
        with caplog.at_level(logging.DEBUG, logger=foreman.__name__):
            await h.run()
        assert [r for r in caplog.records if r.name == foreman.__name__] == []
        assert h.messages()

    async def test_no_session_log_and_project_untouched(self, mh):
        h = mh()
        before = sorted(p.relative_to(h.project) for p in h.project.rglob("*"))
        assert await h.run() is MilestoneStatus.COMPLETE
        after = sorted(p.relative_to(h.project) for p in h.project.rglob("*"))
        assert before == after
        assert not (h.project / ".ai" / "foreman_session.log").exists()


class TestRunMilestoneModelAndEffort:
    async def test_effort_parameter_threading(self, mh):
        h = mh()
        await h.run(effort="high", phase1_effort="medium")
        assert [c["effort"] for c in h.cli_calls] == ["medium", "high"]
        assert "MILESTONE 3 Phase 1 model=run-model effort=medium" in h.messages(logging.INFO)

    async def test_effort_alone_applies_to_both(self, mh):
        h = mh()
        await h.run(effort="low")
        assert [c["effort"] for c in h.cli_calls] == ["low", "low"]

    async def test_no_effort_anywhere(self, mh):
        h = mh()
        await h.run()
        assert [c["effort"] for c in h.cli_calls] == [None, None]
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in h.messages(logging.INFO)

    @pytest.mark.parametrize(
        "n, kwargs, expected, dispatch_model",
        [
            (2, {"phase1_model_map": {2: "sonnet"}}, ["sonnet", "run-model"], "sonnet"),
            (3, {"phase1_model": "haiku"}, ["haiku", "run-model"], "haiku"),
            (3, {}, ["run-model", "run-model"], "run-model"),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(self, mh, n, kwargs, expected, dispatch_model):
        h = mh()
        await h.run(n=n, **kwargs)
        assert [c["model"] for c in h.cli_calls] == expected
        assert any(
            m.startswith(f"MILESTONE {n} Phase 1 model={dispatch_model}")
            for m in h.messages(logging.INFO)
        )


class TestRunMilestoneIntentToAdd:
    async def test_called_once_between_the_phases(self, mh):
        h = mh()
        await h.run()
        assert h.intent_calls == [(h.project, h.logger)]
        assert h.order[:3] == ["cli", "intent", "cli"]

    @pytest.mark.parametrize(
        "results",
        [[(3, "", "boom")], [asyncio.TimeoutError()], [_USAGE_LIMIT]],
    )
    async def test_not_called_when_phase1_does_not_succeed(self, mh, results):
        h = mh(results=results)
        await h.run()
        assert h.intent_calls == []

    async def test_exception_is_non_fatal(self, mh):
        h = mh(intent_exc=RuntimeError("x"))
        assert await h.run() is MilestoneStatus.COMPLETE
        assert len(h.cli_calls) == 2 and len(h.commit_calls) == 1
        assert h.messages(logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing"
        ]


# ======================================================================================
# M27: run_foreman driving the REAL _run_milestone, and the signature detectors
# ======================================================================================

import inspect  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

from app.core.persistence import ThreadRepository  # noqa: E402

_REAL_RUN_MILESTONE = foreman._run_milestone


class LoopHarness:
    """Fakes only the CLI, recovery config and git helpers; _run_milestone stays real (via a spy)."""

    def __init__(self, monkeypatch, results=None):
        self.results = list(results if results is not None else [_OK] * 20)
        self.cli_calls: list[dict] = []
        self.amend_calls: list[tuple] = []
        self.seam_calls: list[tuple[tuple, dict]] = []
        self.statuses: list = []

        async def fake_cli(**kwargs):
            self.cli_calls.append(kwargs)
            return self.results.pop(0)

        async def fake_commit(project_path, n, milestone_path, logger):
            return 0, f"feat: MILESTONE_{n} - T"

        async def fake_gate(project_path, n):
            return True, f"feat: MILESTONE_{n} - T"

        async def fake_intent(project_path, logger):
            return 0

        async def fake_amend(project_path, logger):
            self.amend_calls.append((project_path, logger))
            return 0

        async def spy(*args, **kwargs):
            self.seam_calls.append((args, kwargs))
            status = await _REAL_RUN_MILESTONE(*args, **kwargs)
            self.statuses.append(status)
            return status

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", fake_intent)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
        monkeypatch.setattr(foreman, "_run_milestone", spy)
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config", lambda: _Recovery(0, 1, 1)
        )


@pytest.fixture
def loop(env, monkeypatch):
    def make(results=None):
        return LoopHarness(monkeypatch, results)

    return make


def _ends(project: Path) -> list[dict]:
    return [e for e in events(project) if e["event_type"] == "MILESTONE_END"]


class TestSignatureDetectors:
    def test_invoke_with_recovery_signature(self):
        params = inspect.signature(foreman._invoke_with_recovery).parameters
        assert list(params) == [
            "prompt", "project_path", "milestone_number", "phase", "model", "timeout",
            "recovery", "effort",
        ]
        assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert all(
            p.kind is inspect.Parameter.KEYWORD_ONLY for name, p in params.items() if name != "prompt"
        )
        assert "logger" not in params

    def test_run_git_amend_signature(self):
        sig = inspect.signature(foreman._run_git_amend)
        assert list(sig.parameters) == ["project_path", "logger"]
        assert sig.return_annotation is int

    def test_logger_identity(self):
        assert foreman.logger.name == foreman.__name__
        assert foreman.logger is logging.getLogger(foreman.__name__)

    def test_run_milestone_signature(self):
        params = inspect.signature(_REAL_RUN_MILESTONE).parameters
        assert list(params) == [
            "milestone_number", "milestone_path", "thread_id", "project_path", "model",
            "phase1_model", "phase1_model_map", "container_name", "timeout", "logger", "detail",
            "effort", "phase1_effort",
        ]
        for name in ("effort", "phase1_effort"):
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert params[name].default is None


class TestFileBackedPersistence:
    @pytest.fixture
    def db(self, tmp_path, monkeypatch):
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "m-default")
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
        make_project(tmp_path)
        install(monkeypatch)
        return tmp_path / "data" / "threads.db"

    async def test_read_miss_row_is_visible_to_a_second_connection(self, db, caplog):
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 0
        assert db.is_file()
        repo2 = ThreadRepository(db_path=str(db))
        try:
            row = await repo2.read(CANON)
            assert row is not None
            assert row.status == "complete"
        finally:
            await repo2.close()
        assert any("not found" in r.getMessage() for r in caplog.records)

    async def test_uppercase_uuid_persists_under_canonical_and_is_idempotent(self, db, caplog):
        assert await run_foreman(UPPER, "proj") == 0
        repo2 = ThreadRepository(db_path=str(db))
        try:
            assert await repo2.read(CANON) is not None
            conn = await repo2._get_connection()
            async with conn.execute("SELECT uuid FROM threads") as cur:
                assert [r[0] for r in await cur.fetchall()] == [CANON]
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
                assert await run_foreman(UPPER, "proj") == 0
            assert not [r for r in caplog.records if "not found" in r.getMessage()]
            async with conn.execute("SELECT uuid FROM threads") as cur:
                assert [r[0] for r in await cur.fetchall()] == [CANON]
        finally:
            await repo2.close()


class TestRunForemanTimeout:
    async def test_non_default_timeout_reaches_every_cli_call(self, env, loop, monkeypatch):
        make_project(env)
        monkeypatch.setattr(foreman.config_loader, "get_foreman_timeout", lambda: 1234)
        h = loop()
        assert await run_foreman(CANON, "proj", timeout=4321) == 0
        assert len(h.cli_calls) == 2
        assert [c["timeout"] for c in h.cli_calls] == [4321, 4321]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, env, loop, monkeypatch):
        make_project(env)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
        h = loop()
        assert await run_foreman(CANON, "proj") == 0
        assert [c["model"] for c in h.cli_calls] == ["cfg-model", "cfg-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, env, loop):
        project = make_project(env, (1, 2))
        loop([_OK, _OK, (9, "", "err")])
        assert await run_foreman(CANON, "proj") == 1
        last = _ends(project)[-1]
        assert last["milestone_index"] == 2
        assert last["status"] == "phase1_failed"
        assert last["phase"] == 1
        assert last["returncode"] == 9
        repo = FakeRepo.instances[0]
        assert repo.statuses[-1] == "phase1_failed"
        assert _read_cursor(project) == 1

    async def test_phase2_usage_limit_pause(self, env, loop):
        project = make_project(env)
        loop([_OK, _USAGE_LIMIT])
        assert await run_foreman(CANON, "proj") == 2
        last = _ends(project)[-1]
        assert last["status"] == "paused_usage_limit"
        assert last["phase"] == 2
        assert last["reason"] == "usage_limit_pause"
        assert last["returncode"] != -1
        assert _read_cursor(project) is None
        assert not state_path(project).exists()

    async def test_green_milestone(self, env, loop):
        project = make_project(env)
        h = loop()
        assert await run_foreman(CANON, "proj") == 0
        assert len(h.cli_calls) == 2
        last = _ends(project)[-1]
        assert last["status"] == "complete"
        assert not [k for k in last if k.startswith("phase_3")]
        assert _read_cursor(project) == 1

    async def test_canonical_commit_gate_failure(self, env, loop, monkeypatch, caplog):
        project = make_project(env)
        loop()
        monkeypatch.setattr(
            foreman, "_verify_canonical_commit", AsyncMock(return_value=(False, "wip: other"))
        )
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            assert await run_foreman(CANON, "proj") == 1
        assert not state_path(project).exists()
        last = _ends(project)[-1]
        assert last["phase"] == 2
        assert last["returncode"] == -1
        assert last["reason"] == "missing_canonical_commit"
        assert last["expected_prefix"] == "feat: MILESTONE_1"
        assert last["head_subject"] == "wip: other"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any(
            "PHASE 2 COMPLETION CHECK: FAILED" in m and "Cursor not advanced." in m for m in errors
        )

    async def test_amend_receives_the_module_logger_once_per_milestone(self, env, loop):
        make_project(env, (1, 2))
        h = loop()
        assert await run_foreman(CANON, "proj") == 0
        assert len(h.amend_calls) == 2
        assert all(logger_ is foreman.logger for _, logger_ in h.amend_calls)

    async def test_amend_called_exactly_once_for_one_milestone(self, env, loop):
        make_project(env)
        h = loop()
        assert await run_foreman(CANON, "proj") == 0
        assert len(h.amend_calls) == 1
        assert h.amend_calls[0][1] is foreman.logger


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, env, loop):
        make_project(env, (5,))
        h = loop()
        assert await run_foreman(
            CANON, "proj", timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"},
            phase1_effort="low",
        ) == 0
        args, kwargs = h.seam_calls[0]
        assert len(args) == 11
        assert args[0] == 5
        assert args[1].name == "MILESTONE_5.md"
        assert args[2] == CANON
        assert args[3].name == "proj"
        assert args[4] == "m-default"
        assert args[5] == "p1"
        assert args[6] == {1: "mapped"}
        assert args[7] == "proj-delta-1"
        assert args[8] == 99
        assert args[9] is foreman.logger
        assert isinstance(args[10], dict)
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, env, loop):
        project = make_project(env, (4,))
        h = loop([_OK, (7, "", "bad")])
        assert await run_foreman(
            CANON, "proj", model="mm", phase1_model="p1", effort="high", phase1_effort="low"
        ) == 1
        assert h.statuses == [MilestoneStatus.PHASE2_FAILED]
        evs = events(project)
        assert len(evs) == 2
        start, end = evs
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "proj-delta-1"
        assert (start["model"], start["phase1_model"]) == ("mm", "p1")
        assert (start["effort"], start["phase1_effort"]) == ("high", "low")
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)

    async def test_effort_resolution_through_the_loop(self, env, loop, monkeypatch):
        project = make_project(env)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        h = loop()
        assert await run_foreman(CANON, "proj", phase1_effort="low") == 0
        start = events(project)[0]
        assert start["effort"] == "xhigh" and start["phase1_effort"] == "low"
        _, kwargs = h.seam_calls[0]
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}
        assert [c["effort"] for c in h.cli_calls] == ["low", "xhigh"]

    async def test_start_payload_carries_resolved_values(self, env, loop, monkeypatch):
        project = make_project(env)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        loop()
        assert await run_foreman(CANON, "proj", model="run-model") == 0
        start = events(project)[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "run-model"
