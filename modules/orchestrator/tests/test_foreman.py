"""Unit tests for the Foreman engine core (M22): discovery, state, resolvers and the loop.

``_run_milestone`` and ``_run_git_amend`` are always faked; nothing here calls the seams'
placeholder bodies.
"""

import asyncio
import json
import logging
import os
from pathlib import Path

import pytest

import app.core.persistence as persistence
import app.orchestrator as orchestrator
from app.orchestrator import foreman
from app.orchestrator.foreman import MilestoneStatus

TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROJECT = "proj"


# --------------------------------------------------------------------------- fixtures


class RecordingRepo(persistence.ThreadRepository):
    """In-memory repository that records its path and close; optionally pre-seeded."""

    instances: list = []
    preseed: list = []

    def __init__(self, db_path: str = "threads.db"):
        super().__init__(":memory:")
        self.requested_path = db_path
        self.closed = False
        self._seeded = False
        self.updates: list[str] = []
        RecordingRepo.instances.append(self)

    async def _get_connection(self):
        conn = await super()._get_connection()
        if not self._seeded:
            self._seeded = True
            for seed in RecordingRepo.preseed:
                await self.create(uuid=seed)
        return conn

    async def update(self, thread):
        self.updates.append(thread.status)
        return await super().update(thread)

    async def close(self):
        self.closed = True
        await super().close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A framework root with ``data/proj/.ai/milestones`` and an in-memory repo."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    RecordingRepo.instances = []
    RecordingRepo.preseed = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", RecordingRepo)
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "default-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    project_path = tmp_path / "data" / PROJECT
    (project_path / ".ai" / "milestones").mkdir(parents=True)
    return tmp_path


def make_milestones(root: Path, *numbers: int, project: str = PROJECT) -> Path:
    mdir = root / "data" / project / ".ai" / "milestones"
    for n in numbers:
        (mdir / f"MILESTONE_{n}.md").write_text(f"# {n}", encoding="utf-8")
    return mdir


def project_path_of(root: Path) -> Path:
    return root / "data" / PROJECT


def read_state_file(root: Path) -> dict:
    return json.loads((project_path_of(root) / ".ai" / "foreman_state.json").read_text(encoding="utf-8"))


def seed_state(root: Path, state) -> Path:
    path = project_path_of(root) / ".ai" / "foreman_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def read_events(root: Path, thread_uuid: str) -> list[dict]:
    path = project_path_of(root) / ".claude" / f"{thread_uuid}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class Fakes:
    """Installs fake seams that record calls and replay scripted statuses."""

    def __init__(self, monkeypatch, statuses=None, amend=None, details=None):
        self.run_calls: list[tuple] = []
        self.amend_calls: list[Path] = []
        self.statuses = statuses or {}
        self.details = details or {}
        self.amend_impl = amend

        async def fake_run(number, path, thread_id, project_path, model, phase1_model,
                           phase1_model_map, container_name, timeout, log, detail,
                           *, effort=None, phase1_effort=None):
            self.run_calls.append((number, thread_id, model, container_name, log, effort, phase1_effort))
            detail.update(self.details.get(number, {}))
            return self.statuses.get(number, MilestoneStatus.COMPLETE)

        async def fake_amend(project_path, log):
            self.amend_calls.append(project_path)
            if self.amend_impl is not None:
                return self.amend_impl(project_path)
            return 0

        monkeypatch.setattr(foreman, "_run_milestone", fake_run)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)

    @property
    def numbers(self):
        return [c[0] for c in self.run_calls]


# --------------------------------------------------------------------------- discovery


def test_discover_milestones_regex_and_decoys(tmp_path):
    for name in (
        "MILESTONE_3.md",
        "MILESTONE_3_old.md",
        "MILESTONE_3x.md",
        "MILESTONE_3.md.bak",
        "MILESTONE_PLAN_SD_03b.md",
    ):
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert foreman.discover_milestones(tmp_path) == [(3, tmp_path / "MILESTONE_3.md")]


def test_discover_milestones_sorts_numerically(tmp_path):
    for n in (10, 2, 1):
        (tmp_path / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
    assert [n for n, _ in foreman.discover_milestones(tmp_path)] == [1, 2, 10]


def test_discover_milestones_cursor_filtering(tmp_path):
    mdir = tmp_path / "data" / "p" / ".ai" / "milestones"
    mdir.mkdir(parents=True)
    project_path = tmp_path / "data" / "p"
    for n in (1, 2, 3):
        (mdir / f"MILESTONE_{n}.md").write_text("x", encoding="utf-8")
    (project_path / ".ai" / "foreman_state.json").write_text(
        json.dumps({"last_processed_milestone": 1}), encoding="utf-8"
    )
    assert foreman.discover_milestones(mdir, project_path=project_path) == [
        (2, mdir / "MILESTONE_2.md"),
        (3, mdir / "MILESTONE_3.md"),
    ]
    (project_path / ".ai" / "foreman_state.json").write_text(
        json.dumps({"last_processed_milestone": "2"}), encoding="utf-8"
    )
    assert [n for n, _ in foreman.discover_milestones(mdir, project_path=project_path)] == [1, 2, 3]
    # no state file at all
    (project_path / ".ai" / "foreman_state.json").unlink()
    assert [n for n, _ in foreman.discover_milestones(mdir, project_path=project_path)] == [1, 2, 3]


# --------------------------------------------------------------------------- resolver


class TestResolveProjectRoot:
    def test_env_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == tmp_path

    def test_empty_env_is_ignored(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == Path.cwd() == tmp_path.resolve()

    def test_cwd_fallback(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        monkeypatch.chdir(tmp_path)
        assert foreman._resolve_project_root() == tmp_path.resolve()


# --------------------------------------------------------------------------- enum & resolution


def test_milestone_status_members():
    assert {m.name: m.value for m in MilestoneStatus} == {
        "COMPLETE": "complete",
        "PHASE1_FAILED": "phase1_failed",
        "PHASE2_FAILED": "phase2_failed",
        "TIMEOUT": "timeout",
        "PAUSED_USAGE_LIMIT": "paused_usage_limit",
    }
    assert MilestoneStatus.TIMEOUT == "timeout"
    assert not hasattr(MilestoneStatus, "PHASE3_PENDING")
    assert not hasattr(MilestoneStatus, "RUNNING")


def test_resolve_phase1_model_precedence():
    f = foreman.resolve_phase1_model
    assert f(5, "p1", {5: "m5", "default": "md"}, "m") == "m5"
    assert f(6, "p1", {5: "m5", "default": "md"}, "m") == "md"
    assert f(6, "p1", {5: "m5"}, "m") == "p1"
    assert f(6, "p1", None, "m") == "p1"
    assert f(6, None, None, "m") == "m"
    assert f(5, None, {5: None, "default": None}, "m") == "m"
    assert f(5, "p1", {5: None, "default": None}, "m") == "p1"
    assert f(5, None, {5: None, "default": "md"}, "m") == "md"
    assert f(1, None, None, None) is None


def test_resolve_phase1_effort():
    assert foreman.resolve_phase1_effort("high", "low") == "high"
    assert foreman.resolve_phase1_effort(None, "low") == "low"
    assert foreman.resolve_phase1_effort(None, None) is None


# --------------------------------------------------------------------------- state file


class TestStateFileWrites:
    def test_a_failed_replace_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
        foreman._write_state(tmp_path, {"last_processed_milestone": 1})

        def boom(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr(foreman.os, "replace", boom)
        with pytest.raises(OSError):
            foreman._write_state(tmp_path, {"last_processed_milestone": 2})
        assert foreman._read_cursor(tmp_path) == 1
        monkeypatch.undo()
        foreman._write_state(tmp_path, {"last_processed_milestone": 3})
        assert foreman._read_cursor(tmp_path) == 3
        assert os.listdir(tmp_path / ".ai") == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        foreman._write_state(tmp_path, {"last_processed_milestone": True,
                                        "operator_review": {"milestone": True, "summary": "s"}})
        assert foreman._read_cursor(tmp_path) is None
        assert foreman._read_operator_review(tmp_path) is None
        foreman._write_state(tmp_path, {"last_processed_milestone": 4,
                                        "operator_review": {"milestone": 4, "summary": "s"}})
        assert foreman._read_cursor(tmp_path) == 4
        assert foreman._read_operator_review(tmp_path) == {"milestone": 4, "summary": "s"}

    def test_read_state_shapes(self, tmp_path):
        assert foreman._read_state(tmp_path) == {}
        (tmp_path / ".ai").mkdir()
        (tmp_path / ".ai" / "foreman_state.json").write_text("[1, 2]", encoding="utf-8")
        assert foreman._read_state(tmp_path) == {}
        (tmp_path / ".ai" / "foreman_state.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(tmp_path)


# --------------------------------------------------------------------------- loop: paths


class TestRunForemanValidationAndPaths:
    async def test_database_sits_at_framework_root(self, env, monkeypatch):
        make_milestones(env, 1)
        Fakes(monkeypatch)
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        (repo,) = RecordingRepo.instances
        assert repo.requested_path == str((env / "data" / "threads.db").absolute())
        assert repo.closed

    async def test_repo_closed_when_milestone_raises(self, env, monkeypatch):
        make_milestones(env, 1)

        async def boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(foreman, "_run_milestone", boom)
        with pytest.raises(RuntimeError):
            await foreman.run_foreman(TID, PROJECT, model="m")
        (repo,) = RecordingRepo.instances
        assert repo.closed

    async def test_start_and_end_payloads_are_flat(self, env, monkeypatch):
        make_milestones(env, 7)
        Fakes(monkeypatch, details={7: {"phase": 2, "returncode": 0}})
        assert await foreman.run_foreman(
            TID, PROJECT, model="m", effort="low", phase1_model="p1", phase1_effort="high",
            phase1_model_map={7: "m7"},
        ) == 0
        start, end = read_events(env, TID)
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 7
        assert start["milestone_name"] == "MILESTONE_7"
        assert start["container"] == f"{PROJECT}-delta-1"
        assert start["model"] == "m"
        assert start["phase1_model"] == "m7"
        assert start["effort"] == "low"
        assert start["phase1_effort"] == "high"
        assert "payload" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["milestone_index"] == 7
        assert end["milestone_name"] == "MILESTONE_7"
        assert end["status"] == "complete"
        assert end["phase"] == 2 and end["returncode"] == 0
        assert isinstance(end["duration_seconds"], float)

    async def test_missing_directories_raise(self, env):
        with pytest.raises(FileNotFoundError, match="project directory not found"):
            await foreman.run_foreman(TID, "nope", model="m")
        (env / "data" / "bare").mkdir()
        with pytest.raises(FileNotFoundError, match="milestones directory not found"):
            await foreman.run_foreman(TID, "bare", model="m")

    async def test_model_and_effort_resolved_once_from_config(self, env, monkeypatch):
        make_milestones(env, 1)
        fakes = Fakes(monkeypatch)
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "medium")
        assert await foreman.run_foreman(TID, PROJECT) == 0
        _, thread_id, model, container, log, effort, p1_effort = fakes.run_calls[0]
        assert thread_id == TID  # raw argument goes to the seam
        assert model == "default-model"
        assert effort == "medium"
        assert p1_effort is None
        assert log is foreman.logger


async def test_events_land_in_the_thread_rows_uuid_file(env, monkeypatch):
    upper = TID.upper()
    assert upper != TID
    make_milestones(env, 1)
    Fakes(monkeypatch)
    assert await foreman.run_foreman(upper, PROJECT, model="m") == 0
    assert len(read_events(env, TID)) == 2
    assert not (project_path_of(env) / ".claude" / f"{upper}.jsonl").exists()
    assert {e["thread_id"] for e in read_events(env, TID)} == {TID}


async def test_thread_read_by_canonical_uuid(env, monkeypatch, caplog):
    upper = TID.upper()
    assert upper != TID
    make_milestones(env, 1)
    Fakes(monkeypatch)
    RecordingRepo.preseed = [TID]
    with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
        assert await foreman.run_foreman(upper, PROJECT, model="m") == 0
    assert not [r for r in caplog.records if "not found" in r.getMessage()]
    (repo,) = RecordingRepo.instances
    assert repo.updates == ["complete"]


async def test_missing_thread_row_is_seeded_with_warning(env, monkeypatch, caplog):
    make_milestones(env, 1)
    Fakes(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(f"thread {TID} not found in" in m for m in msgs)


# --------------------------------------------------------------------------- loop: outcomes


async def test_empty_milestones_prints_and_exits_zero(env, monkeypatch, capsys):
    fakes = Fakes(monkeypatch)
    assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
    assert fakes.run_calls == []
    (repo,) = RecordingRepo.instances
    assert repo.closed


@pytest.mark.parametrize(
    "status",
    [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
)
class TestRunForemanFailurePaths:
    async def test_failure_returns_one_and_stops(self, env, monkeypatch, status):
        make_milestones(env, 1, 2, 3)
        fakes = Fakes(monkeypatch, statuses={2: status}, details={2: {"phase": 1, "returncode": 3}})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        assert fakes.numbers == [1, 2]
        assert read_state_file(env) == {"last_processed_milestone": 1}
        assert len(fakes.amend_calls) == 1  # only milestone 1's amend
        (repo,) = RecordingRepo.instances
        assert repo.updates[-1] == status.value
        assert repo.closed
        end = read_events(env, TID)[-1]
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == status.value
        assert end["phase"] == 1 and end["returncode"] == 3

    async def test_failure_on_first_writes_no_cursor_and_no_amend(self, env, monkeypatch, status):
        make_milestones(env, 1, 2)
        fakes = Fakes(monkeypatch, statuses={1: status})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        assert fakes.numbers == [1]
        assert fakes.amend_calls == []
        assert not (project_path_of(env) / ".ai" / "foreman_state.json").exists()
        (repo,) = RecordingRepo.instances
        assert repo.updates == [status.value]


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, env, monkeypatch):
        make_milestones(env, 1, 2)
        fakes = Fakes(monkeypatch, statuses={2: MilestoneStatus.PAUSED_USAGE_LIMIT})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 2
        assert fakes.numbers == [1, 2]
        assert len(fakes.amend_calls) == 1
        assert read_state_file(env) == {"last_processed_milestone": 1}
        (repo,) = RecordingRepo.instances
        assert repo.updates[-1] == "paused_usage_limit"
        assert read_events(env, TID)[-1]["status"] == "paused_usage_limit"

    async def test_pause_on_first_leaves_cursor_unwritten(self, env, monkeypatch):
        make_milestones(env, 1)
        fakes = Fakes(monkeypatch, statuses={1: MilestoneStatus.PAUSED_USAGE_LIMIT})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 2
        assert fakes.amend_calls == []
        assert not (project_path_of(env) / ".ai" / "foreman_state.json").exists()


async def test_cursor_written_before_amend(env, monkeypatch):
    make_milestones(env, 1, 2)
    seen: list[int | None] = []

    def inspect_state(project_path):
        seen.append(json.loads((project_path / ".ai" / "foreman_state.json").read_text())
                    ["last_processed_milestone"])
        return 0

    fakes = Fakes(monkeypatch, amend=inspect_state)
    assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    assert seen == [1, 2]
    assert fakes.numbers == [1, 2]


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)
        fakes = Fakes(monkeypatch, amend=lambda p: 7)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert fakes.numbers == [1, 2]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 2 exited 7 — continuing" in msgs
        assert read_state_file(env)["last_processed_milestone"] == 2

    async def test_exception_warns_and_continues(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2)

        def raiser(project_path):
            raise ValueError("amend broke")

        fakes = Fakes(monkeypatch, amend=raiser)
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert fakes.numbers == [1, 2]
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        expected = f"commit amendment for milestone 2 raised {ValueError('amend broke')!r} — continuing"
        assert expected in msgs
        (repo,) = RecordingRepo.instances
        assert repo.updates[-1] == "complete"


async def test_state_file_preserves_unrelated_keys(env, monkeypatch):
    make_milestones(env, 1, 2, 3)
    seed_state(env, {"custom_key": "preserved", "phase3_pending": 1})
    Fakes(monkeypatch)
    assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    state = read_state_file(env)
    assert state["custom_key"] == "preserved"
    assert state["phase3_pending"] == 1
    assert state["last_processed_milestone"] == 3


async def test_resume_skips_processed_milestones(env, monkeypatch):
    make_milestones(env, 1, 2, 3)
    seed_state(env, {"last_processed_milestone": 2})
    fakes = Fakes(monkeypatch)
    assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    assert fakes.numbers == [3]


# --------------------------------------------------------------------------- operator review


def _banner(n: int, summary: str) -> str:
    return (
        f"===== FOREMAN PAUSED (operator review) — milestone {n} ===== {summary}. "
        f"Milestone {n} is committed and the cursor advanced; read "
        f'.ai/RETROSPECTIVE.md § "Operator Review Requested" for milestone {n}, '
        f"act, and re-run the Foreman to resume from milestone {n + 1}. ======"
    )


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2, 3)
        fakes = Fakes(monkeypatch, details={2: {"operator_review": "look at the seam"}})
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, PROJECT, model="m") == 2
        assert fakes.numbers == [1, 2]
        assert len(fakes.amend_calls) == 2
        state = read_state_file(env)
        assert state["last_processed_milestone"] == 2
        assert state["operator_review"] == {"milestone": 2, "summary": "look at the seam"}
        (repo,) = RecordingRepo.instances
        assert repo.updates[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == _banner(2, "look at the seam")

    async def test_unacknowledged_review_is_not_cleared(self, env, monkeypatch):
        make_milestones(env, 1)
        original = {"operator_review": {"milestone": 1, "summary": "s"}}
        seed_state(env, original)
        Fakes(monkeypatch, statuses={1: MilestoneStatus.PHASE1_FAILED})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        assert read_state_file(env) == original

    async def test_review_above_cursor_is_not_cleared(self, env, monkeypatch):
        make_milestones(env, 3)
        original = {"last_processed_milestone": 1, "operator_review": {"milestone": 2, "summary": "s"}}
        seed_state(env, original)
        Fakes(monkeypatch, statuses={3: MilestoneStatus.PHASE1_FAILED})
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        assert read_state_file(env) == original


class TestOperatorReviewAcknowledgedResume:
    async def test_operator_review_acknowledged_resume(self, env, monkeypatch, caplog):
        make_milestones(env, 1, 2, 3)
        seed_state(env, {"last_processed_milestone": 1, "operator_review": {"milestone": 1, "summary": "s"},
                         "custom_key": "kept"})
        fakes = Fakes(monkeypatch)
        with caplog.at_level(logging.INFO, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert fakes.numbers == [2, 3]
        state = read_state_file(env)
        assert "operator_review" not in state
        assert state["custom_key"] == "kept"
        assert state["last_processed_milestone"] == 3
        assert "Resuming past operator review requested at milestone 1" in [
            r.getMessage() for r in caplog.records if r.levelno == logging.INFO
        ]


async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(env, monkeypatch, capsys):
    make_milestones(env, 1, 2)
    seed_state(env, {"last_processed_milestone": 2, "operator_review": {"milestone": 2, "summary": "s"}})
    fakes = Fakes(monkeypatch)
    assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
    assert fakes.run_calls == []
    assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
    assert read_state_file(env) == {"last_processed_milestone": 2}


# --------------------------------------------------------------------------- facade


def test_package_facade_exports_foreman_names():
    assert orchestrator._LAZY_IMPORTS["run_foreman"] == "app.orchestrator.foreman"
    assert orchestrator._LAZY_IMPORTS["discover_milestones"] == "app.orchestrator.foreman"
    assert orchestrator.run_foreman is foreman.run_foreman
    assert orchestrator.discover_milestones is foreman.discover_milestones
    for key in ("log_event", "MILESTONE_START", "MILESTONE_END", "init_project",
                "start_target_runtime", "BootstrapError"):
        assert key in orchestrator._LAZY_IMPORTS
    assert all(v.startswith("app.") for v in orchestrator._LAZY_IMPORTS.values())


def test_foreman_is_library_only():
    source = Path(foreman.__file__).read_text(encoding="utf-8")
    assert "__main__" not in source
    assert not hasattr(foreman, "main")


# --------------------------------------------------------------------------- M26: _run_milestone body

RM_SUBJECT = "feat: MILESTONE_3 - Example Title"
RM_LIMIT_MSG = "usage limit reached"


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


class RmHarness:
    """Drives ``_run_milestone`` directly with the CLI, git and recovery config faked."""

    def __init__(self, tmp_path, monkeypatch):
        self.project_path = tmp_path / "target"
        self.project_path.mkdir()
        self.milestone_path = self.project_path / "MILESTONE_3.md"
        self.milestone_path.write_text("### Milestone 3: Example Title\n", encoding="utf-8")
        self.cli_calls: list[dict] = []
        self.cli_results: list = []
        self.commit_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.commit_result = (0, RM_SUBJECT)
        self.gate_result = (True, RM_SUBJECT)
        self.amend_calls: list = []

        self.log = logging.getLogger(f"test.rm.{id(self)}")
        self.log.setLevel(logging.DEBUG)
        self.log.propagate = False
        self.handler = _ListHandler()
        self.log.addHandler(self.handler)

        async def fake_cli(**kwargs):
            self.cli_calls.append(kwargs)
            result = self.cli_results.pop(0) if self.cli_results else (0, "", "")
            if isinstance(result, BaseException):
                raise result
            if callable(result):
                return await result()
            return result

        async def fake_commit(project_path, number, path, log):
            self.commit_calls.append((project_path, number, path, log))
            return self.commit_result

        async def fake_gate(project_path, number):
            self.gate_calls.append((project_path, number))
            return self.gate_result

        async def fake_amend(*args, **kwargs):
            self.amend_calls.append(args)
            return 0

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_gate)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
        monkeypatch.setattr(
            foreman.config_loader,
            "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 0, 0),
        )

    async def run(self, *, number=3, model="run-model", phase1_model=None, phase1_model_map=None,
                  timeout=77, effort=None, phase1_effort=None, log=None, detail=None):
        self.detail = {} if detail is None else detail
        return await foreman._run_milestone(
            number, self.milestone_path, "tid", self.project_path, model, phase1_model,
            phase1_model_map, "container", timeout, log or self.log, self.detail,
            effort=effort, phase1_effort=phase1_effort,
        )

    def lines(self, level=None):
        return [r.getMessage() for r in self.handler.records if level is None or r.levelno == level]


@pytest.fixture
def rm(tmp_path, monkeypatch):
    return RmHarness(tmp_path, monkeypatch)


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        extract = foreman._extract_operator_review
        assert extract("  OPERATOR REVIEW REQUESTED: foo") == "foo"
        assert extract("**OPERATOR REVIEW REQUESTED:**") is None
        assert extract("OPERATOR REVIEW REQUESTED: first\nnoise\nOPERATOR REVIEW REQUESTED: second\n") == "second"
        assert extract("OPERATOR REVIEW REQUESTED: " + "a" * 400) == "a" * 300
        assert extract("OPERATOR REVIEW REQUESTED:") == "(no summary given)"
        assert extract("OPERATOR REVIEW REQUESTED:   \n") == "(no summary given)"
        assert extract("nothing to see here") is None
        assert extract("") is None


class TestRunMilestoneFlow:
    async def test_phase1_sentinel_is_ignored(self, rm):
        rm.cli_results = [(0, "OPERATOR REVIEW REQUESTED: p1", ""), (0, "done", "")]
        assert await rm.run() is MilestoneStatus.COMPLETE
        assert "operator_review" not in rm.detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, rm):
        rm.cli_results = [(0, "", ""), (0, "ok\nOPERATOR REVIEW REQUESTED: look here\n", "")]
        assert await rm.run() is MilestoneStatus.COMPLETE
        assert rm.detail == {"operator_review": "look here"}
        assert len(rm.commit_calls) == 1 and len(rm.gate_calls) == 1
        warnings = rm.lines(logging.WARNING)
        assert warnings == ["MILESTONE 3 Phase 2 requested operator review: look here"]

    async def test_effort_parameter_threading(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run(effort="high", phase1_effort="medium")
        assert [c["effort"] for c in rm.cli_calls] == ["medium", "high"]
        assert "MILESTONE 3 Phase 1 model=run-model effort=medium" in rm.lines(logging.INFO)

        rm.cli_calls.clear()
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run(effort="low")
        assert [c["effort"] for c in rm.cli_calls] == ["low", "low"]

        rm.cli_calls.clear()
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run()
        assert [c["effort"] for c in rm.cli_calls] == [None, None]

    async def test_dispatch_logged_before_phase1_call(self, rm):
        rm.cli_results = [asyncio.TimeoutError()]
        assert await rm.run() is MilestoneStatus.TIMEOUT
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in rm.lines(logging.INFO)

    async def test_phase1_model_resolution_in_milestone(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run(number=2, phase1_model_map={2: "sonnet"})
        assert [c["model"] for c in rm.cli_calls] == ["sonnet", "run-model"]
        assert "MILESTONE 2 Phase 1 model=sonnet effort=default" in rm.lines(logging.INFO)

        rm.cli_calls.clear()
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run(phase1_model="haiku")
        assert [c["model"] for c in rm.cli_calls] == ["haiku", "run-model"]
        assert "MILESTONE 3 Phase 1 model=haiku effort=default" in rm.lines(logging.INFO)

        rm.cli_calls.clear()
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run()
        assert [c["model"] for c in rm.cli_calls] == ["run-model", "run-model"]

    async def test_every_phase_pins_project_path_as_cwd(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run()
        assert len(rm.cli_calls) == 2
        for call in rm.cli_calls:
            assert call["project_path"] == str(rm.project_path)
            assert isinstance(call["project_path"], str)
        assert [c["timeout"] for c in rm.cli_calls] == [77, 77]

    async def test_both_phases_receive_the_target_persona_path(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run()
        expected = str(Path(rm.project_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in rm.cli_calls] == [expected, expected]

    async def test_no_phase3_executed(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        assert await rm.run() is MilestoneStatus.COMPLETE
        assert len(rm.cli_calls) == 2
        assert not any(k.startswith("phase_3") or k == "phase3_pending" for k in rm.detail)
        assert rm.amend_calls == []

    async def test_phase1_failure(self, rm):
        rm.cli_results = [(3, "", "boom")]
        assert await rm.run() is MilestoneStatus.PHASE1_FAILED
        assert rm.detail == {"phase": 1, "returncode": 3}
        assert len(rm.cli_calls) == 1 and rm.commit_calls == []
        assert "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'" in rm.lines(logging.ERROR)

    async def test_phase2_failure(self, rm):
        rm.cli_results = [(0, "", ""), (5, "", "bad")]
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
        assert rm.detail == {"phase": 2, "returncode": 5}
        assert rm.commit_calls == [] and rm.gate_calls == []
        assert "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'" in rm.lines(logging.ERROR)

    async def test_phase1_pause_detail_attribution(self, rm):
        rm.cli_results = [(1, RM_LIMIT_MSG, "")]
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert rm.detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(rm.cli_calls) == 1

    async def test_phase2_pause_detail_attribution(self, rm):
        rm.cli_results = [(0, "", ""), (1, RM_LIMIT_MSG, "")]
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        assert rm.detail == {"phase": 2, "returncode": 1, "reason": "usage_limit_pause"}
        assert rm.commit_calls == []

    async def test_phase_exit_code_and_duration_lines(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        await rm.run()
        infos = rm.lines(logging.INFO)
        for phase in (1, 2):
            matching = [m for m in infos if m.startswith(f"MILESTONE 3 Phase {phase} exit_code=0")]
            assert len(matching) == 1 and "duration=" in matching[0]

    async def test_timeout_line_records_the_limit(self, rm):
        rm.cli_results = [asyncio.TimeoutError()]
        assert await rm.run(timeout=42) is MilestoneStatus.TIMEOUT
        assert rm.detail == {"phase": 1, "returncode": None, "timed_out": True}
        errors = rm.lines(logging.ERROR)
        assert len(errors) == 1
        assert errors[0].startswith("MILESTONE 3 Phase 1 TIMEOUT after ")
        assert errors[0].endswith("s (limit=42s)")
        assert not any("exit_code=" in m for m in rm.lines())

    async def test_phase2_timeout_payload(self, rm):
        rm.cli_results = [(0, "", ""), asyncio.TimeoutError()]
        assert await rm.run(timeout=42) is MilestoneStatus.TIMEOUT
        assert rm.detail == {"phase": 2, "returncode": None, "timed_out": True}
        errors = rm.lines(logging.ERROR)
        assert len(errors) == 1 and errors[0].endswith("s (limit=42s)")
        assert errors[0].startswith("MILESTONE 3 Phase 2 TIMEOUT after ")
        assert not any("Phase 2 exit_code=" in m for m in rm.lines())
        assert rm.commit_calls == []

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_still_logs_the_phase_line(self, rm, phase):
        rm.cli_results = [(3, "out", "boom")] if phase == 1 else [(0, "", ""), (3, "out", "boom")]
        await rm.run()
        matching = [m for m in rm.lines(logging.INFO) if m.startswith(f"MILESTONE 3 Phase {phase} exit_code=3")]
        assert len(matching) == 1
        assert "stdout_tail='out'" in matching[0] and "stderr_tail='boom'" in matching[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_still_logs_the_phase_line(self, rm, phase):
        limit = (1, RM_LIMIT_MSG, "")
        rm.cli_results = [limit] if phase == 1 else [(0, "", ""), limit]
        assert await rm.run() is MilestoneStatus.PAUSED_USAGE_LIMIT
        matching = [m for m in rm.lines(logging.INFO) if m.startswith(f"MILESTONE 3 Phase {phase} exit_code=1")]
        assert len(matching) == 1
        assert f"stdout_tail={RM_LIMIT_MSG!r}" in matching[0]

    async def test_clean_run_commits_and_completes(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        assert await rm.run() is MilestoneStatus.COMPLETE
        assert rm.detail == {}
        assert len(rm.commit_calls) == 1 and len(rm.gate_calls) == 1
        assert rm.commit_calls[0][0] == rm.project_path and rm.commit_calls[0][1] == 3
        assert rm.gate_calls == [(rm.project_path, 3)]
        infos = rm.lines(logging.INFO)
        assert f"MILESTONE 3 committed: {RM_SUBJECT}" in infos
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {RM_SUBJECT})" in infos

    async def test_git_commit_failure_ends_milestone(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        rm.commit_result = (1, RM_SUBJECT)
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
        assert rm.detail == {
            "reason": "commit_failed", "phase": 2, "returncode": 1, "expected_subject": RM_SUBJECT,
        }
        assert rm.gate_calls == []
        assert (
            "MILESTONE 3 commit FAILED with exit code 1 "
            "(subject 'feat: MILESTONE_3 - Example Title'). Cursor not advanced."
        ) in rm.lines(logging.ERROR)

    async def test_written_subject_absent_on_complete(self, rm):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        assert await rm.run() is MilestoneStatus.COMPLETE
        assert "written_subject" not in rm.detail

    async def test_canonical_commit_gate_failure_detail(self, rm):
        rm.cli_results = [(0, "", ""), (0, "OPERATOR REVIEW REQUESTED: look here", "")]
        rm.gate_result = (False, "wip: something else")
        assert await rm.run() is MilestoneStatus.PHASE2_FAILED
        assert rm.detail.pop("operator_review") == "look here"
        assert rm.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": RM_SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "wip: something else",
        }
        errors = rm.lines(logging.ERROR)
        assert errors == [
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: wip: something else\n"
            "Cursor not advanced."
        ]

    async def test_phase1_failure_tail_is_bounded(self, rm):
        rm.cli_results = [(4, "", "x" * 400 + "y" * 500)]
        await rm.run()
        assert f"MILESTONE 3 Phase 1 FAILED with exit code 4. stderr_tail={'y' * 500!r}" in rm.lines(logging.ERROR)

    async def test_logs_through_the_received_logger(self, rm, caplog):
        rm.cli_results = [(0, "", ""), (0, "", "")]
        with caplog.at_level(logging.DEBUG):
            await rm.run()
        assert any("MILESTONE 3 committed" in m for m in rm.lines())
        assert not [r for r in caplog.records if r.name == foreman.logger.name]
        assert rm.commit_calls[0][3] is rm.log

    async def test_phase1_stdout_and_duration_reach_the_phase2_prompt(self, rm, monkeypatch):
        async def slow_phase1():
            await asyncio.sleep(0.2)
            return (0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK")

        rm.cli_results = [slow_phase1, (0, "", "")]
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        assert await rm.run() is MilestoneStatus.COMPLETE
        prompt2 = rm.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt2
        assert "PHASE1-STDERR-MARK" not in prompt2
        assert "NOTE: Phase 1 took" in prompt2
        assert "Phase 1 completed in 0.0s" not in prompt2


# --------------------------------------------------------------------------- M27: loop through the real body

import inspect  # noqa: E402
import sqlite3  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

LP_SUBJECT = "feat: MILESTONE_1 - Loop"
LP_LIMIT_MSG = "usage limit reached"


class LoopHarness:
    """Drives ``run_foreman`` with the REAL ``_run_milestone``; only the boundaries are faked.

    The thread repository is a real file-backed one under ``tmp_path/data/threads.db``.
    """

    def __init__(self, root: Path, monkeypatch):
        self.root = root
        self.db_path = root / "data" / "threads.db"
        self.project_path = root / "data" / PROJECT
        self.mdir = self.project_path / ".ai" / "milestones"
        self.mdir.mkdir(parents=True)
        self.cli_calls: list[dict] = []
        self.cli_results: list = []
        self.amend_calls: list[tuple] = []
        self.spy_calls: list[tuple] = []

        async def fake_cli(**kwargs):
            self.cli_calls.append(kwargs)
            return self.cli_results.pop(0) if self.cli_results else (0, "", "")

        async def fake_amend(project_path, log):
            self.amend_calls.append((project_path, log))
            return 0

        self.commit = AsyncMock(return_value=(0, LP_SUBJECT))
        self.gate = AsyncMock(return_value=(True, LP_SUBJECT))

        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: root)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman, "_run_git_commit", self.commit)
        monkeypatch.setattr(foreman, "_verify_canonical_commit", self.gate)
        monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
        monkeypatch.setattr(
            foreman.config_loader, "get_recovery_config",
            lambda: foreman.config_loader.RecoveryConfig(0, 0, 0),
        )
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)

        real = foreman._run_milestone

        async def spy(*args, **kwargs):
            self.spy_calls.append((args, kwargs))
            return await real(*args, **kwargs)

        monkeypatch.setattr(foreman, "_run_milestone", spy)

    def milestones(self, *numbers: int) -> None:
        for n in numbers:
            (self.mdir / f"MILESTONE_{n}.md").write_text(f"### Milestone {n}: Loop\n", encoding="utf-8")

    def events(self, thread_uuid: str = TID) -> list[dict]:
        return read_events(self.root, thread_uuid)

    async def stored_status(self, thread_uuid: str = TID):
        repo = persistence.ThreadRepository(db_path=str(self.db_path))
        try:
            thread = await repo.read(thread_uuid)
        finally:
            await repo.close()
        return None if thread is None else thread.status


@pytest.fixture
def lp(tmp_path, monkeypatch):
    return LoopHarness(tmp_path, monkeypatch)


class TestSignatureDetectors:
    def test_invoke_with_recovery_signature(self):
        params = inspect.signature(foreman._invoke_with_recovery).parameters
        assert list(params) == [
            "prompt", "project_path", "milestone_number", "phase", "model", "timeout", "recovery", "effort",
        ]
        assert params["prompt"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        for name in list(params)[1:]:
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert "logger" not in params

    def test_run_git_amend_signature(self):
        sig = inspect.signature(foreman._run_git_amend)
        assert list(sig.parameters) == ["project_path", "logger"]
        assert len(sig.parameters) == 2
        assert sig.return_annotation is int

    def test_module_logger_identity(self):
        assert foreman.logger.name == foreman.__name__
        assert foreman.logger.name != "foreman"
        assert logging.getLogger(foreman.__name__) is foreman.logger

    def test_run_milestone_signature(self):
        params = inspect.signature(foreman._run_milestone).parameters
        assert list(params) == [
            "milestone_number", "milestone_path", "thread_id", "project_path", "model", "phase1_model",
            "phase1_model_map", "container_name", "timeout", "logger", "detail", "effort", "phase1_effort",
        ]
        for name in list(params)[:11]:
            assert params[name].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD, name
        for name in ("effort", "phase1_effort"):
            assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
            assert params[name].default is None


class TestReadMissPersistence:
    async def test_row_survives_the_run_and_is_visible_to_a_second_connection(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert lp.db_path.is_file()
        repo2 = persistence.ThreadRepository(db_path=str(lp.db_path))
        try:
            thread = await repo2.read(TID)
        finally:
            await repo2.close()
        assert thread is not None and thread.status == "complete"

    async def test_upper_case_uuid_is_stored_under_the_canonical_form(self, lp, caplog):
        upper = TID.upper()
        assert upper != TID
        lp.milestones(1)
        assert await foreman.run_foreman(upper, PROJECT, model="m") == 0
        repo2 = persistence.ThreadRepository(db_path=str(lp.db_path))
        try:
            assert await repo2.read(TID) is not None
            assert await repo2.read(upper) is None
        finally:
            await repo2.close()

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert await foreman.run_foreman(upper, PROJECT, model="m") == 0
        assert not [r for r in caplog.records if "not found" in r.getMessage()]
        conn = sqlite3.connect(str(lp.db_path))
        try:
            rows = conn.execute("SELECT uuid FROM threads").fetchall()
        finally:
            conn.close()
        assert rows == [(TID,)]


class TestTimeoutAndModelThroughTheLoop:
    async def test_timeout_reaches_the_cli_on_every_call(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m", timeout=999) == 0
        assert [c["timeout"] for c in lp.cli_calls] == [999, 999]

    async def test_no_phase_reaches_the_cli_with_model_none(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model=None) == 0
        assert [c["model"] for c in lp.cli_calls] == ["cfg-model", "cfg-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, lp):
        lp.milestones(1, 2)
        lp.cli_results = [(0, "", ""), (0, "", ""), (9, "", "err")]
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        end = lp.events()[-1]
        assert end["event_type"] == "MILESTONE_END"
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        assert await lp.stored_status() == "phase1_failed"
        assert read_state_file(lp.root) == {"last_processed_milestone": 1}


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(
            TID, PROJECT, timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"}, phase1_effort="low",
        ) == 0
        ((args, kwargs),) = lp.spy_calls
        assert len(args) == 11
        assert args[0] == 1
        assert args[1] == lp.mdir / "MILESTONE_1.md"
        assert args[2] == TID
        assert args[3] == lp.project_path
        assert args[4:9] == ("cfg-model", "p1", {1: "mapped"}, f"{PROJECT}-delta-1", 99)
        assert args[9] is foreman.logger
        assert isinstance(args[10], dict)
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, lp):
        lp.milestones(4)
        lp.cli_results = [(0, "", ""), (7, "", "bad")]
        assert await foreman.run_foreman(TID, PROJECT, model="m", effort="medium", phase1_effort="low") == 1
        start, end = lp.events()
        assert len(lp.spy_calls) == 1
        assert start["event_type"] == "MILESTONE_START"
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == f"{PROJECT}-delta-1"
        assert start["model"] == "m" and start["phase1_model"] == "m"
        assert start["effort"] == "medium" and start["phase1_effort"] == "low"
        assert "milestone_number" not in start
        assert end["event_type"] == "MILESTONE_END"
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2 and end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)


class TestLoopProperties:
    async def test_effort_resolution_through_the_loop(self, lp, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m", phase1_effort="low") == 0
        start = lp.events()[0]
        assert start["effort"] == "xhigh" and start["phase1_effort"] == "low"
        ((_, kwargs),) = lp.spy_calls
        assert kwargs["effort"] == "xhigh" and kwargs["phase1_effort"] == "low"

    async def test_start_payload_carries_resolved_values(self, lp, monkeypatch):
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        start = lp.events()[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "m" == start["model"]

    async def test_phase2_usage_limit_pause(self, lp):
        lp.milestones(1)
        lp.cli_results = [(0, "", ""), (1, LP_LIMIT_MSG, "")]
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 2
        end = lp.events()[-1]
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert await lp.stored_status() == "paused_usage_limit"
        assert not (lp.project_path / ".ai" / "foreman_state.json").exists()

    async def test_green_milestone_has_no_phase3(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert len(lp.cli_calls) == 2
        end = lp.events()[-1]
        assert end["status"] == "complete"
        assert not [k for k in end if k.startswith("phase_3")]
        assert read_state_file(lp.root)["last_processed_milestone"] == 1
        assert await lp.stored_status() == "complete"

    async def test_canonical_commit_gate_failure(self, lp, caplog):
        lp.milestones(1)
        lp.gate.return_value = (False, "feat: wrong")
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            assert await foreman.run_foreman(TID, PROJECT, model="m") == 1
        assert not (lp.project_path / ".ai" / "foreman_state.json").exists()
        end = lp.events()[-1]
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2 and end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "feat: wrong"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("PHASE 2 COMPLETION CHECK: FAILED" in m and "Cursor not advanced." in m for m in errors)
        assert lp.amend_calls == []

    async def test_completed_milestone_amends_once_with_the_module_logger(self, lp):
        lp.milestones(1)
        assert await foreman.run_foreman(TID, PROJECT, model="m") == 0
        assert len(lp.amend_calls) == 1
        assert lp.amend_calls[0][0] == lp.project_path
        assert lp.amend_calls[0][1] is foreman.logger
