"""Tests for the Foreman engine core (``app.orchestrator.foreman``): discovery, cursor state,
model/effort resolution, the repository lifecycle and the milestone loop over faked seams.

The loop tests replace the two execution seams (``_run_milestone``, ``_run_git_amend``) with
fakes. The execution-body tests at the end of the file call ``_run_milestone`` and
``_extract_operator_review`` directly, with the CLI, git and recovery-config helpers faked.
"""
import ast
import asyncio
import inspect
import json
import re
import logging
import os
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import pytest

import app.orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    MilestoneStatus,
    discover_milestones,
    resolve_phase1_effort,
    resolve_phase1_model,
)

PROJECT = "demo"
# A UUID WITH hex letters, so its upper-case form differs from the canonical one.
CANONICAL_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UPPER_UUID = CANONICAL_UUID.upper()
DIGIT_UUID = "12345678-1234-1234-1234-123456789012"

EMPTY_SIGNAL = "No unprocessed milestones found. Exiting."

PRE_M22_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}
M22_LAZY_IMPORTS = {
    "run_foreman": "app.orchestrator.foreman",
    "discover_milestones": "app.orchestrator.foreman",
}


def _banner(n: int, summary: str) -> str:
    return (
        f"===== FOREMAN PAUSED (operator review) — milestone {n} ===== {summary}. "
        f"Milestone {n} is committed and the cursor advanced; read .ai/RETROSPECTIVE.md "
        f"§ \"Operator Review Requested\" for milestone {n}, act, and re-run the Foreman "
        f"to resume from milestone {n + 1}. ======"
    )


# --------------------------------------------------------------------------- fixtures / fakes


class Framework:
    """A framework root in ``tmp_path`` with one project, ``data/demo``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project_path = root / "data" / PROJECT
        self.milestones_dir = self.project_path / ".ai" / "milestones"
        self.milestones_dir.mkdir(parents=True)
        self.state_file = self.project_path / ".ai" / "foreman_state.json"

    def add_milestones(self, *numbers: int) -> None:
        for n in numbers:
            (self.milestones_dir / f"MILESTONE_{n}.md").write_text(f"# M{n}\n", encoding="utf-8")

    def write_state(self, state: Any) -> None:
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def read_state(self) -> Any:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def events(self, thread_id: str = CANONICAL_UUID) -> list[dict]:
        path = self.project_path / ".claude" / f"{thread_id}.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class RepoRecorder:
    """Shared record of every ``MemoryRepo`` built during a test."""

    def __init__(self) -> None:
        self.instances: list[Any] = []
        self.seed: list[str] = []


def _memory_repo_class(recorder: RepoRecorder) -> type:
    base = foreman.persistence.ThreadRepository

    class MemoryRepo(base):  # type: ignore[misc, valid-type]
        def __init__(self, db_path: str = "threads.db") -> None:
            super().__init__(db_path=":memory:")
            self.given_db_path = db_path
            self.closed = False
            self.read_ids: list[str] = []
            self.created: list[str | None] = []
            self.updates: list[str] = []
            self.final_rows: list[tuple] = []
            self._seeded = False
            recorder.instances.append(self)

        async def _seed(self) -> None:
            if not self._seeded:
                self._seeded = True
                for seed_uuid in recorder.seed:
                    await base.create(self, uuid=seed_uuid)

        async def read(self, uuid: str):  # type: ignore[override]
            await self._seed()
            self.read_ids.append(uuid)
            return await super().read(uuid)

        async def create(self, uuid: str | None = None):  # type: ignore[override]
            await self._seed()
            self.created.append(uuid)
            return await super().create(uuid=uuid)

        async def update(self, thread):  # type: ignore[override]
            self.updates.append(thread.status)
            return await super().update(thread)

        async def close(self) -> None:
            if self._connection is not None:
                async with self._connection.execute(
                    "SELECT uuid, status FROM threads ORDER BY uuid"
                ) as cursor:
                    self.final_rows = [tuple(row) for row in await cursor.fetchall()]
            self.closed = True
            await super().close()

    return MemoryRepo


class FakeRunner:
    """Fake ``_run_milestone``: returns a per-milestone status and records every call."""

    def __init__(self, fw: Framework, statuses: dict[int, MilestoneStatus] | None = None) -> None:
        self.fw = fw
        self.statuses = statuses or {}
        self.details: dict[int, dict] = {}
        self.raises: dict[int, BaseException] = {}
        self.clock: list[float] | None = None
        self.calls: list[dict] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> MilestoneStatus:
        names = (
            "milestone_number", "milestone_path", "thread_id", "project_path", "model",
            "phase1_model", "phase1_model_map", "container_name", "timeout", "logger", "detail",
        )
        assert len(args) == len(names)
        call = dict(zip(names, args))
        call["kwargs"] = kwargs
        self.calls.append(call)
        n = call["milestone_number"]
        if self.clock is not None:
            self.clock[0] += 5.0
        if n in self.raises:
            raise self.raises[n]
        call["detail"].update(self.details.get(n, {}))
        return self.statuses.get(n, MilestoneStatus.COMPLETE)

    @property
    def numbers(self) -> list[int]:
        return [c["milestone_number"] for c in self.calls]


class FakeAmend:
    """Fake ``_run_git_amend``: records the cursor it sees and returns ``rc`` (or raises)."""

    def __init__(self, fw: Framework, rc: int = 0, exc: BaseException | None = None) -> None:
        self.fw = fw
        self.rc = rc
        self.exc = exc
        self.seen_cursors: list[Any] = []
        self.loggers: list[logging.Logger] = []

    async def __call__(self, project_path: Path, logger: logging.Logger) -> int:
        assert Path(project_path) == self.fw.project_path
        self.loggers.append(logger)
        state = self.fw.read_state() if self.fw.state_file.exists() else {}
        self.seen_cursors.append(state.get("last_processed_milestone"))
        if self.exc is not None:
            raise self.exc
        return self.rc


@pytest.fixture
def fw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Framework:
    root = tmp_path / "framework"
    root.mkdir()
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(root))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    return Framework(root)


@pytest.fixture
def repos(monkeypatch: pytest.MonkeyPatch) -> RepoRecorder:
    recorder = RepoRecorder()
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", _memory_repo_class(recorder))
    return recorder


@pytest.fixture
def runner(fw: Framework, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner(fw)
    monkeypatch.setattr(foreman, "_run_milestone", fake)
    return fake


@pytest.fixture
def amend(fw: Framework, monkeypatch: pytest.MonkeyPatch) -> FakeAmend:
    fake = FakeAmend(fw)
    monkeypatch.setattr(foreman, "_run_git_amend", fake)
    return fake


async def _run(**kwargs: Any) -> int:
    kwargs.setdefault("thread_id", CANONICAL_UUID)
    kwargs.setdefault("project_name", PROJECT)
    kwargs.setdefault("model", "test-model")
    return await foreman.run_foreman(**kwargs)


# --------------------------------------------------------------------------- module shape


class TestModuleShape:
    def test_library_only_no_main_entrypoint(self) -> None:
        tree = ast.parse(Path(foreman.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name):
                assert node.left.id != "__name__", "foreman.py must not carry a __main__ guard"
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                assert "argparse" not in modules

    def test_module_logger_is_a_logger(self) -> None:
        assert isinstance(foreman.logger, logging.Logger)


def test_milestone_status_members() -> None:
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert MilestoneStatus.TIMEOUT == "timeout"
    assert issubclass(MilestoneStatus, str)
    assert "PHASE3_PENDING" not in MilestoneStatus.__members__
    assert "RUNNING" not in MilestoneStatus.__members__


# --------------------------------------------------------------------------- resolution helpers


class TestResolveProjectRoot:
    def test_env_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "fw"))
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == tmp_path / "fw"

    def test_empty_env_is_ignored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")

        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == tmp_path

    def test_app_tier_when_env_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == tmp_path

    def test_app_root_exists_probes_app(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert foreman._app_root_exists() == Path("/app").exists()


class TestResolvePhase1Model:
    def test_map_entry_wins(self) -> None:
        m = {3: "routed", "default": "map-default"}
        assert resolve_phase1_model(3, "p1", m, "base") == "routed"

    def test_map_default_next(self) -> None:
        m = {3: "routed", "default": "map-default"}
        assert resolve_phase1_model(4, "p1", m, "base") == "map-default"

    def test_phase1_model_next(self) -> None:
        assert resolve_phase1_model(4, "p1", {3: "routed"}, "base") == "p1"
        assert resolve_phase1_model(4, "p1", None, "base") == "p1"

    def test_model_last(self) -> None:
        assert resolve_phase1_model(4, None, None, "base") == "base"
        assert resolve_phase1_model(4, None, {}, None) is None

    def test_none_values_fall_through(self) -> None:
        m = {4: None, "default": None}
        assert resolve_phase1_model(4, "p1", m, "base") == "p1"
        assert resolve_phase1_model(4, None, {4: None, "default": "d"}, "base") == "d"

    def test_no_string_key_coercion(self) -> None:
        assert resolve_phase1_model(4, None, {"4": "string-key"}, "base") == "base"


class TestResolvePhase1Effort:
    def test_phase1_effort_wins(self) -> None:
        assert resolve_phase1_effort("low", "high") == "low"

    def test_falls_back_to_effort(self) -> None:
        assert resolve_phase1_effort(None, "high") == "high"
        assert resolve_phase1_effort(None, None) is None


# --------------------------------------------------------------------------- state file


class TestStateFileWrites:
    def test_write_creates_ai_dir_and_round_trips(self, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        foreman._write_state(project, {"last_processed_milestone": 4, "k": "v"})
        state_file = project / ".ai" / "foreman_state.json"
        assert json.loads(state_file.read_text(encoding="utf-8")) == {
            "last_processed_milestone": 4,
            "k": "v",
        }
        assert sorted(p.name for p in (project / ".ai").iterdir()) == ["foreman_state.json"]
        assert foreman._read_state(project) == {"last_processed_milestone": 4, "k": "v"}
        assert foreman._read_cursor(project) == 4

    def test_a_failed_replace_leaves_the_previous_state_intact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = tmp_path / "proj"
        foreman._write_state(project, {"last_processed_milestone": 1})

        def broken_replace(src: Any, dst: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(foreman.os, "replace", broken_replace)
        with pytest.raises(OSError, match="disk full"):
            foreman._write_state(project, {"last_processed_milestone": 2})
        assert foreman._read_cursor(project) == 1
        monkeypatch.undo()

        foreman._write_state(project, {"last_processed_milestone": 2})
        assert foreman._read_cursor(project) == 2
        assert sorted(p.name for p in (project / ".ai").iterdir()) == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        foreman._write_state(
            project,
            {"last_processed_milestone": True, "operator_review": {"milestone": True, "summary": "s"}},
        )
        assert foreman._read_cursor(project) is None
        assert foreman._read_operator_review(project) is None

        # Paired positive case on the same shape: an int is accepted.
        foreman._write_state(
            project,
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"}},
        )
        assert foreman._read_cursor(project) == 1
        assert foreman._read_operator_review(project) == {"milestone": 1, "summary": "s"}

    def test_missing_file_reads_empty(self, tmp_path: Path) -> None:
        assert foreman._read_state(tmp_path) == {}
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None

    def test_non_dict_root_reads_empty(self, tmp_path: Path) -> None:
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("[1, 2]", encoding="utf-8")
        assert foreman._read_state(tmp_path) == {}
        assert foreman._read_cursor(tmp_path) is None

    def test_invalid_json_propagates(self, tmp_path: Path) -> None:
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(tmp_path)
        with pytest.raises(json.JSONDecodeError):
            foreman._read_cursor(tmp_path)

    def test_review_entry_shapes(self, tmp_path: Path) -> None:
        foreman._write_state(tmp_path, {"operator_review": "not a dict"})
        assert foreman._read_operator_review(tmp_path) is None
        foreman._write_state(tmp_path, {"operator_review": {"milestone": "3"}})
        assert foreman._read_operator_review(tmp_path) is None
        foreman._write_state(tmp_path, {"operator_review": {"milestone": 3}})
        assert foreman._read_operator_review(tmp_path) == {"milestone": 3}


# --------------------------------------------------------------------------- discovery


class TestDiscoverMilestones:
    def test_whole_name_match_rejects_decoys(self, tmp_path: Path) -> None:
        for name in (
            "MILESTONE_3.md",
            "MILESTONE_3_old.md",
            "MILESTONE_3x.md",
            "MILESTONE_3.md.bak",
            "MILESTONE_PLAN_SD_03b.md",
        ):
            (tmp_path / name).write_text("x", encoding="utf-8")
        assert discover_milestones(tmp_path) == [(3, tmp_path / "MILESTONE_3.md")]

    def test_sorted_numerically(self, tmp_path: Path) -> None:
        for n in (10, 2, 1):
            (tmp_path / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        assert discover_milestones(tmp_path) == [
            (1, tmp_path / "MILESTONE_1.md"),
            (2, tmp_path / "MILESTONE_2.md"),
            (10, tmp_path / "MILESTONE_10.md"),
        ]

    def test_cursor_filters_when_project_path_given(self, tmp_path: Path) -> None:
        milestones_dir = tmp_path / "ms"
        milestones_dir.mkdir()
        for n in (1, 2, 3):
            (milestones_dir / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        foreman._write_state(tmp_path, {"last_processed_milestone": 2})

        assert discover_milestones(milestones_dir, project_path=tmp_path) == [
            (3, milestones_dir / "MILESTONE_3.md")
        ]
        assert [n for n, _ in discover_milestones(milestones_dir)] == [1, 2, 3]

    def test_bool_cursor_does_not_filter(self, tmp_path: Path) -> None:
        milestones_dir = tmp_path / "ms"
        milestones_dir.mkdir()
        for n in (1, 2):
            (milestones_dir / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
        foreman._write_state(tmp_path, {"last_processed_milestone": True})
        assert [n for n, _ in discover_milestones(milestones_dir, project_path=tmp_path)] == [1, 2]


# --------------------------------------------------------------------------- run_foreman


class TestRunForemanEmptyList:
    async def test_no_milestones_prints_signal_and_returns_0(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        capsys: pytest.CaptureFixture,
    ) -> None:
        assert await _run() == 0
        assert capsys.readouterr().out == EMPTY_SIGNAL + "\n"
        assert runner.calls == []
        assert repos.instances[0].closed

    async def test_all_milestones_below_cursor(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        capsys: pytest.CaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2)
        fw.write_state({"last_processed_milestone": 2})
        assert await _run() == 0
        assert capsys.readouterr().out == EMPTY_SIGNAL + "\n"
        assert runner.calls == []
        assert amend.seen_cursors == []


class TestRunForemanSuccess:
    async def test_runs_all_in_order(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        capsys: pytest.CaptureFixture,
    ) -> None:
        fw.add_milestones(3, 1, 2)
        assert await _run() == 0
        assert runner.numbers == [1, 2, 3]
        assert fw.read_state() == {"last_processed_milestone": 3}
        assert amend.seen_cursors == [1, 2, 3]
        repo = repos.instances[0]
        assert repo.updates == ["complete", "complete", "complete"]
        assert repo.final_rows == [(CANONICAL_UUID, "complete")]
        assert repo.closed
        assert EMPTY_SIGNAL not in capsys.readouterr().out

    async def test_resumes_after_cursor(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1, 2, 3)
        fw.write_state({"last_processed_milestone": 1})
        assert await _run() == 0
        assert runner.numbers == [2, 3]

    async def test_state_file_preserves_unrelated_keys(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1, 2, 3)
        fw.write_state({"custom_key": "preserved", "phase3_pending": 1})
        assert await _run() == 0
        state = fw.read_state()
        assert state["custom_key"] == "preserved"
        assert state["phase3_pending"] == 1
        assert state["last_processed_milestone"] == 3

    async def test_cursor_written_before_amend(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1, 2)
        assert await _run() == 0
        assert amend.seen_cursors == [1, 2]

    async def test_seams_receive_the_module_logger_and_keyword_effort(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1)
        assert await _run(effort="high", phase1_effort="low", phase1_model="p1") == 0
        [call] = runner.calls
        assert call["logger"] is foreman.logger
        assert amend.loggers == [foreman.logger]
        assert call["kwargs"] == {"effort": "high", "phase1_effort": "low"}
        assert call["thread_id"] == CANONICAL_UUID
        assert call["project_path"] == fw.project_path
        assert call["milestone_path"] == fw.milestones_dir / "MILESTONE_1.md"
        assert call["model"] == "test-model"
        assert call["phase1_model"] == "p1"
        assert call["container_name"] == f"{PROJECT}-delta-1"

    async def test_duration_is_per_milestone(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fw.add_milestones(1, 2, 3)
        clock = [100.0]
        runner.clock = clock
        monkeypatch.setattr(foreman, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        assert await _run() == 0
        ends = [e for e in fw.events() if e["event_type"] == "MILESTONE_END"]
        assert [e["duration_seconds"] for e in ends] == [5.0, 5.0, 5.0]


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2)
        amend.rc = 7
        with caplog.at_level(logging.WARNING):
            assert await _run() == 0
        assert runner.numbers == [1, 2]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 1 exited 7 — continuing" in warnings
        assert "commit amendment for milestone 2 exited 7 — continuing" in warnings
        assert fw.read_state()["last_processed_milestone"] == 2

    async def test_exception_warns_and_continues(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2)
        exc = RuntimeError("git exploded")
        amend.exc = exc
        with caplog.at_level(logging.WARNING):
            assert await _run() == 0
        assert runner.numbers == [1, 2]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert f"commit amendment for milestone 1 raised {exc!r} — continuing" in warnings
        assert f"commit amendment for milestone 2 raised {exc!r} — continuing" in warnings
        assert repos.instances[0].updates == ["complete", "complete"]

    async def test_zero_logs_no_warning(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1)
        with caplog.at_level(logging.WARNING):
            assert await _run() == 0
        assert not any("commit amendment" in r.getMessage() for r in caplog.records)


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "status",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_returns_1_and_freezes_cursor(
        self, status: MilestoneStatus, fw: Framework, repos: RepoRecorder, runner: FakeRunner,
        amend: FakeAmend,
    ) -> None:
        fw.add_milestones(1, 2)
        runner.statuses = {1: status}
        runner.details = {1: {"phase": 2, "returncode": 3}}
        assert await _run() == 1
        assert runner.numbers == [1]
        assert not fw.state_file.exists()
        assert amend.seen_cursors == []
        repo = repos.instances[0]
        assert repo.updates == [status.value]
        assert repo.final_rows == [(CANONICAL_UUID, status.value)]
        assert repo.closed
        [end] = [e for e in fw.events() if e["event_type"] == "MILESTONE_END"]
        assert end["status"] == status.value
        assert end["phase"] == 2 and end["returncode"] == 3

    async def test_end_payload_hardcodes_no_discriminators(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1)
        runner.statuses = {1: MilestoneStatus.PHASE1_FAILED}
        assert await _run() == 1
        [end] = [e for e in fw.events() if e["event_type"] == "MILESTONE_END"]
        assert "phase" not in end and "returncode" not in end and "reason" not in end


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1, 2)
        fw.write_state({"last_processed_milestone": 0})
        runner.statuses = {1: MilestoneStatus.PAUSED_USAGE_LIMIT}
        runner.details = {1: {"phase": 1, "returncode": 1}}
        assert await _run() == 2
        assert runner.numbers == [1]
        assert fw.read_state() == {"last_processed_milestone": 0}
        assert amend.seen_cursors == []
        repo = repos.instances[0]
        assert repo.updates == ["paused_usage_limit"]
        assert repo.final_rows == [(CANONICAL_UUID, "paused_usage_limit")]
        [end] = [e for e in fw.events() if e["event_type"] == "MILESTONE_END"]
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 1


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2)
        summary = "the seam shape changed"
        runner.details = {1: {"operator_review": summary}}
        with caplog.at_level(logging.INFO):
            assert await _run() == 2
        assert runner.numbers == [1]
        assert amend.seen_cursors == [1]
        state = fw.read_state()
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": summary}
        assert repos.instances[0].updates[-1] == "complete"
        assert repos.instances[0].final_rows == [(CANONICAL_UUID, "complete")]
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert [r.getMessage() for r in errors] == [_banner(1, summary)]
        assert errors[0].levelname == "ERROR"

    async def test_unacknowledged_review_is_not_cleared(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1)
        fw.write_state({"operator_review": {"milestone": 1, "summary": "s"}})
        before = fw.state_file.read_text(encoding="utf-8")
        runner.statuses = {1: MilestoneStatus.PHASE1_FAILED}
        with caplog.at_level(logging.INFO):
            assert await _run() == 1
        assert fw.state_file.read_text(encoding="utf-8") == before
        assert not any("Resuming past operator review" in r.getMessage() for r in caplog.records)


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2, 3)
        fw.write_state(
            {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"},
             "custom_key": "kept"}
        )
        with caplog.at_level(logging.INFO):
            assert await _run() == 0
        assert runner.numbers == [2, 3]
        state = fw.read_state()
        assert "operator_review" not in state
        assert state["custom_key"] == "kept"
        assert state["last_processed_milestone"] == 3
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "Resuming past operator review requested at milestone 1" in infos

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture,
    ) -> None:
        fw.add_milestones(1, 2)
        fw.write_state(
            {"last_processed_milestone": 2, "operator_review": {"milestone": 2, "summary": "s"}}
        )
        with caplog.at_level(logging.INFO):
            assert await _run() == 0
        assert runner.calls == []
        assert capsys.readouterr().out == EMPTY_SIGNAL + "\n"
        assert fw.read_state() == {"last_processed_milestone": 2}
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "Resuming past operator review requested at milestone 2" in infos

    async def test_review_above_cursor_is_kept(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1, 2, 3)
        fw.write_state(
            {"last_processed_milestone": 1, "operator_review": {"milestone": 2, "summary": "s"}}
        )
        runner.statuses = {2: MilestoneStatus.PHASE1_FAILED}
        assert await _run() == 1
        assert fw.read_state()["operator_review"] == {"milestone": 2, "summary": "s"}


class TestRunForemanValidationAndPaths:
    async def test_database_sits_at_framework_root(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1)
        assert await _run() == 0
        [repo] = repos.instances
        assert repo.given_db_path == str((fw.root / "data" / "threads.db").absolute())
        assert repo.closed

    async def test_repo_closed_when_milestone_raises(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1)
        runner.raises = {1: RuntimeError("boom")}
        with pytest.raises(RuntimeError, match="boom"):
            await _run()
        assert repos.instances[0].closed
        assert not fw.state_file.exists()

    async def test_start_and_end_payloads_are_flat(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(7)
        runner.details = {7: {"phase": 2}}
        assert await _run(phase1_model_map={7: "routed"}, effort="high", phase1_effort="low") == 0
        start, end = fw.events()
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 7
        assert start["milestone_name"] == "MILESTONE_7"
        assert "payload" not in start
        assert start["container"] == f"{PROJECT}-delta-1"
        assert start["model"] == "test-model"
        assert start["phase1_model"] == "routed"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert end["event_type"] == "MILESTONE_END"
        assert end["milestone_index"] == 7
        assert end["milestone_name"] == "MILESTONE_7"
        assert end["status"] == "complete"
        assert end["phase"] == 2
        assert isinstance(end["duration_seconds"], float)
        assert "payload" not in end

    async def test_events_land_in_the_thread_rows_uuid_file(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        assert UPPER_UUID != CANONICAL_UUID
        fw.add_milestones(1)
        assert await _run(thread_id=UPPER_UUID) == 0
        events = fw.events(CANONICAL_UUID)
        assert [e["event_type"] for e in events] == ["MILESTONE_START", "MILESTONE_END"]
        assert all(e["thread_id"] == CANONICAL_UUID for e in events)
        assert not (fw.project_path / ".claude" / f"{UPPER_UUID}.jsonl").exists()
        assert repos.instances[0].read_ids == [CANONICAL_UUID]

    async def test_seeded_row_is_read_by_the_canonical_uuid(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        assert UPPER_UUID != CANONICAL_UUID
        fw.add_milestones(1)
        repos.seed = [CANONICAL_UUID]
        with caplog.at_level(logging.WARNING):
            assert await _run(thread_id=UPPER_UUID) == 0
        assert not any("not found" in r.getMessage() for r in caplog.records)
        repo = repos.instances[0]
        assert repo.created == []
        assert repo.final_rows == [(CANONICAL_UUID, "complete")]

    async def test_invalid_thread_id_raises(self, fw: Framework, repos: RepoRecorder) -> None:
        fw.add_milestones(1)
        with pytest.raises(ValueError):
            await _run(thread_id="not-a-uuid")
        assert repos.instances == []

    async def test_missing_project_dir(self, fw: Framework, repos: RepoRecorder) -> None:
        missing = fw.root / "data" / "nope"
        with pytest.raises(FileNotFoundError) as info:
            await _run(project_name="nope")
        assert str(info.value) == f"project directory not found: {missing}"
        assert repos.instances == []

    async def test_missing_milestones_dir(self, fw: Framework, repos: RepoRecorder) -> None:
        (fw.root / "data" / "bare").mkdir()
        milestones = fw.root / "data" / "bare" / ".ai" / "milestones"
        with pytest.raises(FileNotFoundError) as info:
            await _run(project_name="bare")
        assert str(info.value) == f"milestones directory not found: {milestones}"

    async def test_model_and_effort_defaults_from_config(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fw.add_milestones(1)
        assert await _run(model=None, container_name="explicit") == 0
        [start, _] = fw.events()
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == "cfg-model"
        assert start["effort"] is None
        assert start["phase1_effort"] is None
        assert start["container"] == "explicit"
        assert runner.calls[0]["kwargs"] == {"effort": None, "phase1_effort": None}

    async def test_effort_default_from_config_when_set(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "medium")
        fw.add_milestones(1)
        assert await _run() == 0
        [start, _] = fw.events()
        assert start["effort"] == "medium"
        assert start["phase1_effort"] == "medium"

    async def test_digit_uuid_canonical_form(
        self, fw: Framework, repos: RepoRecorder, runner: FakeRunner, amend: FakeAmend
    ) -> None:
        fw.add_milestones(1)
        assert await _run(thread_id=DIGIT_UUID) == 0
        assert repos.instances[0].read_ids == [DIGIT_UUID]


# --------------------------------------------------------------------------- lazy exports


class TestLazyExports:
    def test_new_items_registered_with_absolute_paths(self) -> None:
        assert M22_LAZY_IMPORTS.items() <= app.orchestrator._LAZY_IMPORTS.items()

    def test_no_prior_key_removed(self) -> None:
        assert PRE_M22_LAZY_IMPORTS.items() <= app.orchestrator._LAZY_IMPORTS.items()

    def test_package_import_resolves(self) -> None:
        from app.orchestrator import discover_milestones as dm, run_foreman as rf

        assert rf is foreman.run_foreman
        assert dm is foreman.discover_milestones
        assert "run_foreman" in dir(app.orchestrator)
        assert os.path.basename(foreman.__file__) == "foreman.py"


# --------------------------------------------------------------------------- execution body
#
# These tests call ``_run_milestone`` directly. ``tools.invoke_claude_cli`` is faked beneath the
# real ``_invoke_with_recovery``; the recovery config and the three git helpers are faked too, so
# no test reaches the CLI or runs git. The milestone's lines are read from a CALLER-SUPPLIED
# logger that does not propagate, so a body logging through the module logger fails them.

SUBJECT = "feat: MILESTONE_3 - Example Title"
LIMIT_MESSAGE = "You've hit your usage limit"
OK_RESULT = (0, "ok", "")


class _Delayed:
    """A scripted CLI result returned after ``seconds`` of (real) waiting."""

    def __init__(self, seconds: float, result: tuple) -> None:
        self.seconds = seconds
        self.result = result


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class Body:
    """Faked collaborators of ``_run_milestone`` plus the caller logger it logs through."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self.project_path = tmp_path / "data" / "demo"
        milestones = self.project_path / ".ai" / "milestones"
        milestones.mkdir(parents=True)
        self.milestone_path = milestones / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n", encoding="utf-8")

        self.results: list[Any] = [OK_RESULT, OK_RESULT]
        self.cli_calls: list[dict] = []
        self.ita_calls: list[tuple] = []
        self.ita_exc: BaseException | None = None
        self.commit_calls: list[tuple] = []
        self.commit_result: tuple[int, str] = (0, SUBJECT)
        self.gate_calls: list[tuple] = []
        self.gate_result: tuple[bool, str] | None = None
        self.amend_calls: list[tuple] = []

        self.logger = logging.getLogger(f"test.foreman.body.{name}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.handler = _ListHandler()
        self.logger.addHandler(self.handler)

        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(
                api_retry_max=0, api_retry_base_delay_seconds=0, usage_limit_wait_cap_minutes=60
            ),
        )
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self._cli)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self._intent_to_add)
        monkeypatch.setattr(foreman, "_run_git_commit", self._commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self._gate)
        monkeypatch.setattr(foreman, "_run_git_amend", self._amend)

    def close(self) -> None:
        self.logger.removeHandler(self.handler)

    async def _cli(self, **kwargs: Any) -> tuple:
        self.cli_calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, _Delayed):
            await asyncio.sleep(result.seconds)
            result = result.result
        if isinstance(result, BaseException):
            raise result
        return result

    async def _intent_to_add(self, project_path: Path, logger: logging.Logger) -> int:
        self.ita_calls.append((project_path, logger, len(self.cli_calls)))
        if self.ita_exc is not None:
            raise self.ita_exc
        return 0

    async def _commit(
        self, project_path: Path, milestone_number: int, milestone_path: Path, logger: logging.Logger
    ) -> tuple[int, str]:
        self.commit_calls.append((project_path, milestone_number, milestone_path, logger))
        return self.commit_result

    async def _gate(self, project_path: Path, milestone_number: int) -> tuple[bool, str]:
        self.gate_calls.append((project_path, milestone_number))
        if self.gate_result is not None:
            return self.gate_result
        return True, self.commit_result[1]

    async def _amend(self, project_path: Path, logger: logging.Logger) -> int:
        self.amend_calls.append((project_path, logger))
        return 0

    async def run(
        self,
        detail: dict | None = None,
        *,
        milestone_number: int = 3,
        model: str | None = "run-model",
        phase1_model: str | None = None,
        phase1_model_map: dict | None = None,
        timeout: int | None = 1800,
        **kwargs: Any,
    ) -> tuple[MilestoneStatus, dict]:
        detail = {} if detail is None else detail
        status = await foreman._run_milestone(
            milestone_number,
            self.milestone_path,
            CANONICAL_UUID,
            self.project_path,
            model,
            phase1_model,
            phase1_model_map,
            "demo-delta-1",
            timeout,
            self.logger,
            detail,
            **kwargs,
        )
        return status, detail

    def messages(self, level: int | None = None) -> list[str]:
        return [
            r.getMessage() for r in self.handler.records if level is None or r.levelno == level
        ]

    def lines_containing(self, needle: str) -> list[str]:
        return [m for m in self.messages() if needle in m]

    @property
    def models(self) -> list[Any]:
        return [c["model"] for c in self.cli_calls]

    @property
    def efforts(self) -> list[Any]:
        return [c["effort"] for c in self.cli_calls]


@pytest.fixture
def body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    harness = Body(tmp_path, monkeypatch, re.sub(r"\W", "_", request.node.name))
    yield harness
    harness.close()


class TestRunMilestoneFlow:
    async def test_effort_parameter_threading(self, body: Body) -> None:
        status, _ = await body.run(effort="high", phase1_effort="medium")
        assert status == MilestoneStatus.COMPLETE
        assert body.efforts == ["medium", "high"]
        assert body.lines_containing("Phase 1 model=") == [
            "MILESTONE 3 Phase 1 model=run-model effort=medium"
        ]

    @pytest.mark.parametrize(
        ("kwargs", "expected_efforts", "dispatch"),
        [
            ({"effort": "low"}, ["low", "low"], "MILESTONE 3 Phase 1 model=run-model effort=low"),
            ({}, [None, None], "MILESTONE 3 Phase 1 model=run-model effort=default"),
        ],
    )
    async def test_effort_fallbacks(
        self, body: Body, kwargs: dict, expected_efforts: list, dispatch: str
    ) -> None:
        await body.run(**kwargs)
        assert body.efforts == expected_efforts
        assert body.lines_containing("Phase 1 model=") == [dispatch]

    async def test_dispatch_line_is_logged_before_the_phase1_call(self, body: Body) -> None:
        body.results = [asyncio.TimeoutError()]
        status, _ = await body.run()
        assert status == MilestoneStatus.TIMEOUT
        info = body.messages(logging.INFO)
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in info

    @pytest.mark.parametrize(
        ("kwargs", "expected_models"),
        [
            ({"phase1_model_map": {2: "sonnet"}}, ["sonnet", "run-model"]),
            ({"phase1_model": "haiku"}, ["haiku", "run-model"]),
            ({}, ["run-model", "run-model"]),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(
        self, body: Body, kwargs: dict, expected_models: list
    ) -> None:
        body.commit_result = (0, "feat: MILESTONE_2 - Example Title")
        status, _ = await body.run(milestone_number=2, **kwargs)
        assert status == MilestoneStatus.COMPLETE
        assert body.models == expected_models
        dispatch = body.lines_containing("Phase 1 model=")
        assert len(dispatch) == 1
        assert dispatch[0].startswith(f"MILESTONE 2 Phase 1 model={expected_models[0]} ")

    async def test_every_phase_pins_project_path_as_cwd(self, body: Body) -> None:
        await body.run()
        assert len(body.cli_calls) == 2
        for call in body.cli_calls:
            assert call["project_path"] == str(body.project_path)
            assert isinstance(call["project_path"], str)

    async def test_timeout_is_forwarded_to_both_phases(self, body: Body) -> None:
        await body.run(timeout=1234)
        assert [c["timeout"] for c in body.cli_calls] == [1234, 1234]

    async def test_both_phases_receive_the_target_persona_path(self, body: Body) -> None:
        await body.run()
        expected = str(Path(body.project_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in body.cli_calls] == [expected, expected]

    async def test_phase1_failure(self, body: Body) -> None:
        body.results = [(3, "", "boom")]
        status, detail = await body.run()
        assert status == MilestoneStatus.PHASE1_FAILED
        assert detail == {"phase": 1, "returncode": 3}
        assert len(body.cli_calls) == 1
        assert body.commit_calls == []
        assert body.messages(logging.ERROR) == [
            "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'"
        ]

    async def test_phase2_failure(self, body: Body) -> None:
        body.results = [OK_RESULT, (5, "", "bad")]
        status, detail = await body.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail == {"phase": 2, "returncode": 5}
        assert body.commit_calls == []
        assert body.gate_calls == []
        assert body.messages(logging.ERROR) == [
            "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'"
        ]

    async def test_failed_line_tail_is_bounded(self, body: Body) -> None:
        body.results = [(3, "", "x" * 400 + "y" * 500)]
        await body.run()
        assert body.messages(logging.ERROR) == [
            f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}"
        ]

    async def test_phase1_pause_detail_attribution(self, body: Body) -> None:
        body.results = [(1, LIMIT_MESSAGE, "")]
        status, detail = await body.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(body.cli_calls) == 1
        assert body.commit_calls == []

    async def test_phase2_pause_detail_attribution(self, body: Body) -> None:
        body.results = [OK_RESULT, (1, LIMIT_MESSAGE, "")]
        status, detail = await body.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert detail["phase"] == 2
        assert detail["reason"] == "usage_limit_pause"
        assert detail["returncode"] == 1
        assert "timed_out" not in detail
        assert body.commit_calls == []

    async def test_phase2_timeout_payload(self, body: Body) -> None:
        body.results = [OK_RESULT, asyncio.TimeoutError()]
        status, detail = await body.run()
        assert status == MilestoneStatus.TIMEOUT
        assert detail == {"phase": 2, "returncode": None, "timed_out": True}
        assert body.commit_calls == []

    async def test_phase2_prompt_carries_phase1_stdout_not_stderr(self, body: Body) -> None:
        body.results = [(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), OK_RESULT]
        await body.run()
        phase2_prompt = body.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in phase2_prompt
        assert "PHASE1-STDERR-MARK" not in phase2_prompt

    async def test_phase2_prompt_carries_the_measured_phase1_duration(
        self, body: Body, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        body.results = [_Delayed(0.2, OK_RESULT), OK_RESULT]
        await body.run()
        phase2_prompt = body.cli_calls[1]["prompt"]
        assert "NOTE: Phase 1 took" in phase2_prompt
        assert "Phase 1 completed in 0.0s" not in phase2_prompt

    async def test_no_phase3_executed(self, body: Body) -> None:
        status, detail = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert len(body.cli_calls) == 2
        assert not [key for key in detail if key.startswith("phase_3")]

    async def test_body_does_not_amend(self, body: Body) -> None:
        status, _ = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert body.amend_calls == []


class TestRunMilestonePhaseLogLines:
    async def test_phase_exit_code_and_duration_lines(self, body: Body) -> None:
        await body.run()
        phase1 = body.lines_containing("Phase 1 exit_code=")
        phase2 = body.lines_containing("Phase 2 exit_code=")
        assert len(phase1) == 1 and len(phase2) == 1
        assert re.fullmatch(
            r"MILESTONE 3 Phase 1 exit_code=0 duration=\d+\.\ds stdout_tail='ok' stderr_tail=''",
            phase1[0],
        )
        assert re.fullmatch(
            r"MILESTONE 3 Phase 2 exit_code=0 duration=\d+\.\ds stdout_tail='ok' stderr_tail=''",
            phase2[0],
        )
        info = body.messages(logging.INFO)
        assert phase1[0] in info and phase2[0] in info

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_still_emits_one_result_line(self, body: Body, phase: int) -> None:
        body.results = [(3, "out", "boom")] if phase == 1 else [OK_RESULT, (3, "out", "boom")]
        await body.run()
        lines = body.lines_containing(f"MILESTONE 3 Phase {phase} exit_code=")
        assert len(lines) == 1
        assert lines[0].startswith(f"MILESTONE 3 Phase {phase} exit_code=3 duration=")
        assert lines[0].endswith("stdout_tail='out' stderr_tail='boom'")

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_still_emits_one_result_line(
        self, body: Body, phase: int
    ) -> None:
        paused = (1, LIMIT_MESSAGE, "")
        body.results = [paused] if phase == 1 else [OK_RESULT, paused]
        status, _ = await body.run()
        assert status == MilestoneStatus.PAUSED_USAGE_LIMIT
        lines = body.lines_containing(f"MILESTONE 3 Phase {phase} exit_code=")
        assert len(lines) == 1
        assert lines[0].startswith(f"MILESTONE 3 Phase {phase} exit_code=1 duration=")
        assert f"stdout_tail={LIMIT_MESSAGE!r}" in lines[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, body: Body, phase: int) -> None:
        body.results = (
            [asyncio.TimeoutError()] if phase == 1 else [OK_RESULT, asyncio.TimeoutError()]
        )
        status, detail = await body.run(timeout=1800)
        assert status == MilestoneStatus.TIMEOUT
        assert detail == {"phase": phase, "returncode": None, "timed_out": True}
        errors = body.messages(logging.ERROR)
        assert len(errors) == 1
        assert re.fullmatch(
            rf"MILESTONE 3 Phase {phase} TIMEOUT after \d+\.\ds \(limit=1800s\)", errors[0]
        )
        assert body.lines_containing(f"Phase {phase} exit_code=") == []
        if phase == 1:
            assert body.lines_containing("exit_code=") == []


class TestRunMilestoneIntentToAdd:
    async def test_runs_once_between_the_two_phases(self, body: Body) -> None:
        status, _ = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert body.ita_calls == [(body.project_path, body.logger, 1)]
        assert len(body.cli_calls) == 2

    @pytest.mark.parametrize(
        "phase1_result",
        [(3, "", "boom"), asyncio.TimeoutError(), (1, LIMIT_MESSAGE, "")],
        ids=["failed", "timed_out", "paused"],
    )
    async def test_not_called_after_a_phase1_that_did_not_succeed(
        self, body: Body, phase1_result: Any
    ) -> None:
        body.results = [phase1_result]
        status, _ = await body.run()
        assert status != MilestoneStatus.COMPLETE
        assert body.ita_calls == []

    async def test_exception_is_logged_and_the_milestone_continues(self, body: Body) -> None:
        body.ita_exc = RuntimeError("x")
        status, _ = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert len(body.cli_calls) == 2
        assert len(body.commit_calls) == 1
        assert body.messages(logging.WARNING) == [
            "MILESTONE 3 intent-to-add raised RuntimeError('x') — continuing"
        ]


class TestExtractOperatorReview:
    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            ("  OPERATOR REVIEW REQUESTED: foo", "foo"),
            ("**OPERATOR REVIEW REQUESTED:**", None),
            (
                "OPERATOR REVIEW REQUESTED: first\nmore text\nOPERATOR REVIEW REQUESTED: second",
                "second",
            ),
            ("OPERATOR REVIEW REQUESTED: " + "a" * 300 + "b" * 100, "a" * 300),
            ("done\nOPERATOR REVIEW REQUESTED:", "(no summary given)"),
            ("OPERATOR REVIEW REQUESTED:    ", "(no summary given)"),
            ("all good, nothing to flag", None),
            ("", None),
        ],
    )
    def test_extract_operator_review_cases(self, stdout: str, expected: str | None) -> None:
        assert foreman._extract_operator_review(stdout) == expected


class TestRunMilestoneOperatorReview:
    async def test_phase1_sentinel_is_ignored(self, body: Body) -> None:
        body.results = [(0, "OPERATOR REVIEW REQUESTED: from phase 1", ""), OK_RESULT]
        status, detail = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert "operator_review" not in detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(
        self, body: Body
    ) -> None:
        body.results = [OK_RESULT, (0, "done\nOPERATOR REVIEW REQUESTED: check the seam", "")]
        status, detail = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert detail == {"operator_review": "check the seam"}
        assert len(body.commit_calls) == 1
        assert len(body.gate_calls) == 1
        assert body.messages(logging.WARNING) == [
            "MILESTONE 3 Phase 2 requested operator review: check the seam"
        ]


class TestRunMilestoneCommitAndGate:
    async def test_clean_run_commits_and_completes(self, body: Body) -> None:
        status, detail = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert detail == {}
        assert body.commit_calls == [(body.project_path, 3, body.milestone_path, body.logger)]
        assert body.gate_calls == [(body.project_path, 3)]
        info = body.messages(logging.INFO)
        assert f"MILESTONE 3 committed: {SUBJECT}" in info
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {SUBJECT})" in info
        assert body.messages(logging.ERROR) == []

    async def test_git_commit_failure_ends_milestone(self, body: Body) -> None:
        body.commit_result = (1, SUBJECT)
        status, detail = await body.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": SUBJECT,
        }
        assert body.gate_calls == []
        assert body.messages(logging.ERROR) == [
            f"MILESTONE 3 commit FAILED with exit code 1 (subject {SUBJECT!r}). "
            "Cursor not advanced."
        ]

    async def test_canonical_commit_gate_failure_detail(self, body: Body) -> None:
        body.results = [OK_RESULT, (0, "OPERATOR REVIEW REQUESTED: look here", "")]
        body.gate_result = (False, "chore: unrelated")
        status, detail = await body.run()
        assert status == MilestoneStatus.PHASE2_FAILED
        assert detail.pop("operator_review") == "look here"
        assert detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "chore: unrelated",
        }
        assert body.messages(logging.ERROR) == [
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: chore: unrelated\n"
            "Cursor not advanced."
        ]
        assert not [m for m in body.messages() if "COMPLETION CHECK: PASSED" in m]

    async def test_written_subject_absent_on_complete(self, body: Body) -> None:
        status, detail = await body.run()
        assert status == MilestoneStatus.COMPLETE
        assert "written_subject" not in detail


# --------------------------------------------------------------------------- signature detectors
#
# A value-level call test cannot see a SHAPE: these pin the arity, order and parameter kinds of
# the seams the loop and the body call, so a caller/callee drift fails here.


def test_invoke_with_recovery_signature() -> None:
    params = inspect.signature(foreman._invoke_with_recovery).parameters
    assert list(params) == [
        "prompt", "project_path", "milestone_number", "phase", "model", "timeout", "recovery",
        "effort",
    ]
    assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    for name in list(params)[1:]:
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
    assert "logger" not in params


def test_run_git_amend_signature() -> None:
    sig = inspect.signature(foreman._run_git_amend)
    assert list(sig.parameters) == ["project_path", "logger"]
    assert typing.get_type_hints(foreman._run_git_amend)["return"] is int


def test_module_logger_is_named_by_the_module_dunder_name() -> None:
    assert foreman.logger.name == foreman.__name__
    # The detector discriminates: a hand-picked short name fails the same comparison.
    assert logging.getLogger("foreman").name != foreman.__name__


def test_run_milestone_signature() -> None:
    params = inspect.signature(foreman._run_milestone).parameters
    assert list(params) == [
        "milestone_number", "milestone_path", "thread_id", "project_path", "model",
        "phase1_model", "phase1_model_map", "container_name", "timeout", "logger", "detail",
        "effort", "phase1_effort",
    ]
    for name in ("effort", "phase1_effort"):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert params[name].default is None, name


# --------------------------------------------------------------------------- through the loop
#
# These tests drive ``run_foreman`` with the REAL ``_run_milestone`` body. Only the CLI wrapper,
# the recovery config and the four git helpers are faked. Where a test reads what
# ``_run_milestone`` receives, a delegating spy records the call and awaits the real function.

LIMIT_NO_RESET = "You've hit your session limit · resets 2pm (America/Merida)"


class Loop:
    """CLI, recovery config and git helpers faked beneath the real ``_run_milestone``."""

    def __init__(self, fw: Framework, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fw = fw
        self.results: list[tuple] = []
        self.cli_calls: list[dict] = []
        self.ita_calls: list[tuple] = []
        self.commit_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.amend_calls: list[tuple] = []
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(
                api_retry_max=0, api_retry_base_delay_seconds=0, usage_limit_wait_cap_minutes=60
            ),
        )
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", self._cli)
        monkeypatch.setattr(foreman, "_run_git_intent_to_add", self._intent_to_add)
        monkeypatch.setattr(foreman, "_run_git_commit", self._commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self._gate)
        monkeypatch.setattr(foreman, "_run_git_amend", self._amend)

    async def _cli(self, **kwargs: Any) -> tuple:
        self.cli_calls.append(kwargs)
        return self.results.pop(0) if self.results else OK_RESULT

    async def _intent_to_add(self, project_path: Path, logger: logging.Logger) -> int:
        self.ita_calls.append((project_path, logger))
        return 0

    async def _commit(
        self, project_path: Path, milestone_number: int, milestone_path: Path, logger: logging.Logger
    ) -> tuple[int, str]:
        self.commit_calls.append((project_path, milestone_number))
        return 0, f"feat: MILESTONE_{milestone_number} - M{milestone_number}"

    async def _gate(self, project_path: Path, milestone_number: int) -> tuple[bool, str]:
        self.gate_calls.append((project_path, milestone_number))
        return True, f"feat: MILESTONE_{milestone_number} - M{milestone_number}"

    async def _amend(self, project_path: Path, logger: logging.Logger) -> int:
        self.amend_calls.append((project_path, logger))
        return 0

    def ends(self) -> list[dict]:
        return [e for e in self.fw.events() if e["event_type"] == "MILESTONE_END"]


class RunMilestoneSpy:
    """Records each call's arguments, then awaits the REAL ``_run_milestone`` with them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real = foreman._run_milestone
        self.calls: list[tuple[tuple, dict]] = []
        monkeypatch.setattr(foreman, "_run_milestone", self)

    async def __call__(self, *args: Any, **kwargs: Any) -> MilestoneStatus:
        self.calls.append((args, kwargs))
        return await self.real(*args, **kwargs)


@pytest.fixture
def loop(fw: Framework, monkeypatch: pytest.MonkeyPatch) -> Loop:
    return Loop(fw, monkeypatch)


@pytest.fixture
def spy(loop: Loop, monkeypatch: pytest.MonkeyPatch) -> RunMilestoneSpy:
    return RunMilestoneSpy(monkeypatch)


class TestReadMissPersistence:
    async def test_read_miss_row_persists_under_the_canonical_uuid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # File-backed on purpose: the property is cross-connection persistence, which a
        # ``:memory:`` database cannot show (it dies with run_foreman's own repo.close()).
        fw = Framework(tmp_path)
        loop = Loop(fw, monkeypatch)
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
        db_path = tmp_path / "data" / "threads.db"
        raw_thread_id = CANONICAL_UUID
        assert raw_thread_id.upper() != raw_thread_id

        fw.add_milestones(1)
        with caplog.at_level(logging.WARNING, logger=foreman.__name__):
            assert await _run(thread_id=raw_thread_id.upper()) == 0
        # The first run IS a read miss: its warning names the canonical UUID.
        assert any(
            f"thread {raw_thread_id} not found in" in r.getMessage() for r in caplog.records
        )
        caplog.clear()
        assert db_path.is_file()

        repo2 = foreman.persistence.ThreadRepository(db_path=str(db_path))
        try:
            row = await repo2.read(raw_thread_id)
            assert row is not None
            assert row.UUID == raw_thread_id
            assert row.status == "complete"
        finally:
            await repo2.close()

        fw.add_milestones(2)
        with caplog.at_level(logging.WARNING, logger=foreman.__name__):
            assert await _run(thread_id=raw_thread_id.upper()) == 0
        assert not any("not found in" in r.getMessage() for r in caplog.records)
        assert len(loop.cli_calls) == 4

        async with aiosqlite.connect(str(db_path)) as conn:
            async with conn.execute("SELECT uuid FROM threads") as cursor:
                rows = [tuple(r) for r in await cursor.fetchall()]
        assert rows == [(raw_thread_id,)]


class TestTimeoutThroughTheLoop:
    async def test_non_default_timeout_reaches_the_cli(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(foreman.config_loader, "get_foreman_timeout", lambda: 1800)
        assert 450 != foreman.config_loader.get_foreman_timeout()
        fw.add_milestones(1)
        assert await _run(timeout=450) == 0
        assert [c["timeout"] for c in loop.cli_calls] == [450, 450]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            foreman.config_loader, "get_default_claude_model", lambda: "configured-default-model"
        )
        fw.add_milestones(1)
        assert await _run(model=None) == 0
        assert [c["model"] for c in loop.cli_calls] == ["configured-default-model"] * 2


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(
        self, fw: Framework, repos: RepoRecorder, loop: Loop
    ) -> None:
        fw.add_milestones(1, 2)
        loop.results = [OK_RESULT, OK_RESULT, (9, "", "err")]
        assert await _run() == 1
        end = loop.ends()[-1]
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        assert repos.instances[0].final_rows == [(CANONICAL_UUID, "phase1_failed")]
        assert fw.read_state()["last_processed_milestone"] == 1


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, spy: RunMilestoneSpy
    ) -> None:
        fw.add_milestones(1)
        assert await _run(
            model=None, timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"},
            phase1_effort="low",
        ) == 0
        [(args, kwargs)] = spy.calls
        assert len(args) == 11
        assert args[:9] == (
            1, fw.milestones_dir / "MILESTONE_1.md", CANONICAL_UUID, fw.project_path,
            "cfg-model", "p1", {1: "mapped"}, f"{PROJECT}-delta-1", 99,
        )
        assert args[9] is foreman.logger
        assert isinstance(args[10], dict)
        assert kwargs == {"effort": None, "phase1_effort": "low"}
        # The real body ran: Phase 1 took the mapped model and its effort, Phase 2 the run's.
        assert [(c["model"], c["effort"]) for c in loop.cli_calls] == [
            ("mapped", "low"), ("cfg-model", None),
        ]

    async def test_milestone_events_payloads(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, spy: RunMilestoneSpy
    ) -> None:
        fw.add_milestones(4)
        loop.results = [(0, "", ""), (7, "", "bad")]
        assert await _run(phase1_model="p1", effort="high", phase1_effort="low") == 1
        events = fw.events()
        assert [e["event_type"] for e in events] == ["MILESTONE_START", "MILESTONE_END"]
        start, end = events
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == f"{PROJECT}-delta-1"
        assert start["model"] == "test-model"
        assert start["phase1_model"] == "p1"
        assert start["effort"] == "high"
        assert start["phase1_effort"] == "low"
        assert "milestone_number" not in start
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)
        # ``detail`` was filled by the real body, not by the spy.
        [(args, _)] = spy.calls
        assert args[10] == {"phase": 2, "returncode": 7}


class TestEffortResolutionThroughTheLoop:
    async def test_configured_effort_and_explicit_phase1_effort(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, spy: RunMilestoneSpy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        fw.add_milestones(1)
        assert await _run(phase1_effort="low") == 0
        start = fw.events()[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        [(_, kwargs)] = spy.calls
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}
        assert [c["effort"] for c in loop.cli_calls] == ["low", "xhigh"]

    async def test_start_payload_carries_resolved_values(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, spy: RunMilestoneSpy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        fw.add_milestones(1)
        assert await _run(model=None) == 0
        start = fw.events()[0]
        assert start["model"] == "cfg-model"
        assert start["phase1_model"] == "cfg-model"
        assert start["phase1_effort"] == "xhigh"
        assert [(c["model"], c["effort"]) for c in loop.cli_calls] == [
            ("cfg-model", "xhigh"), ("cfg-model", "xhigh"),
        ]


class TestOutcomesThroughTheLoop:
    async def test_phase2_usage_limit_pause(
        self, fw: Framework, repos: RepoRecorder, loop: Loop
    ) -> None:
        fw.add_milestones(1, 2)
        loop.results = [OK_RESULT, OK_RESULT, (0, "ok", ""), (1, "", LIMIT_NO_RESET)]
        assert await _run() == 2
        assert fw.read_state()["last_processed_milestone"] == 1
        end = loop.ends()[-1]
        assert end["milestone_index"] == 2
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert len(loop.amend_calls) == 1
        assert repos.instances[0].final_rows == [(CANONICAL_UUID, "paused_usage_limit")]

    async def test_green_milestone_without_phase3(
        self, fw: Framework, repos: RepoRecorder, loop: Loop
    ) -> None:
        fw.add_milestones(1)
        assert await _run() == 0
        assert len(loop.cli_calls) == 2
        end = loop.ends()[-1]
        assert end["status"] == "complete"
        assert not [k for k in end if k.startswith("phase_3")]
        assert fw.read_state()["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure(
        self, fw: Framework, repos: RepoRecorder, loop: Loop, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(
            foreman, "_verify_canonical_commit",
            AsyncMock(return_value=(False, "feat: wrong subject")),
        )
        fw.add_milestones(1)
        with caplog.at_level(logging.ERROR, logger=foreman.__name__):
            assert await _run() == 1
        assert not fw.state_file.exists()
        end = loop.ends()[-1]
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "feat: wrong subject"
        assert loop.amend_calls == []
        errors = [
            r.getMessage().splitlines()
            for r in caplog.records
            if r.name == foreman.__name__ and r.levelno == logging.ERROR
        ]
        assert any(
            "PHASE 2 COMPLETION CHECK: FAILED" in lines and "Cursor not advanced." in lines
            for lines in errors
        )

    async def test_amend_receives_the_module_logger(
        self, fw: Framework, repos: RepoRecorder, loop: Loop
    ) -> None:
        fw.add_milestones(1)
        assert await _run() == 0
        [(project_path, amend_logger)] = loop.amend_calls
        assert project_path == fw.project_path
        assert amend_logger is foreman.logger
