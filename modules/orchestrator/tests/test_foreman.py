"""Unit tests for the Foreman engine core (scaffold, discovery, state, loop transitions)."""

import json
import logging
import os
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    MilestoneStatus,
    discover_milestones,
    resolve_phase1_effort,
    resolve_phase1_model,
)

CANON = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UPPER = CANON.upper()
FOREMAN_LOGGER = foreman.__name__


# --------------------------------------------------------------------------- fixtures


def _make_project(root: Path, numbers=(1, 2, 3), name="proj") -> Path:
    milestones = root / "data" / name / ".ai" / "milestones"
    milestones.mkdir(parents=True)
    for n in numbers:
        (milestones / f"MILESTONE_{n}.md").write_text(f"# {n}", encoding="utf-8")
    return root / "data" / name


def _state_path(project: Path) -> Path:
    return project / ".ai" / "foreman_state.json"


def _write_raw_state(project: Path, state: dict) -> None:
    path = _state_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _read_raw_state(project: Path) -> dict:
    return json.loads(_state_path(project).read_text(encoding="utf-8"))


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def repos(monkeypatch):
    """Patch ThreadRepository with an in-memory subclass that records its lifecycle."""

    class RecordingRepo(foreman.persistence.ThreadRepository):
        instances: list = []
        seed: list = []

        def __init__(self, db_path: str = "threads.db"):
            super().__init__(":memory:")
            self.given_db_path = db_path
            self.closed = False
            self.statuses: list[str] = []
            self.rows_at_close = None
            self.creates = 0
            RecordingRepo.instances.append(self)

        async def _get_connection(self):
            fresh = self._connection is None
            conn = await super()._get_connection()
            if fresh:
                for seeded in RecordingRepo.seed:
                    await super().create(uuid=seeded)
            return conn

        async def create(self, uuid=None):
            self.creates += 1
            return await super().create(uuid=uuid)

        async def update(self, thread):
            self.statuses.append(thread.status)
            return await super().update(thread)

        async def close(self):
            if self._connection is not None:
                async with self._connection.execute("SELECT uuid FROM threads") as cur:
                    self.rows_at_close = [r[0] for r in await cur.fetchall()]
            self.closed = True
            await super().close()

    RecordingRepo.instances = []
    RecordingRepo.seed = []
    monkeypatch.setattr(foreman.persistence, "ThreadRepository", RecordingRepo)
    return RecordingRepo


@pytest.fixture
def events(monkeypatch):
    captured: list[dict] = []

    async def fake_log_event(project_path, thread_id, event_type, payload):
        captured.append(
            {
                "project_path": project_path,
                "thread_id": thread_id,
                "event_type": event_type,
                "payload": payload,
            }
        )

    monkeypatch.setattr(foreman.observability, "log_event", fake_log_event)
    return captured


@pytest.fixture
def seams(monkeypatch):
    """Fake both seams. `script` maps milestone number -> status (default COMPLETE)."""

    class Seams:
        def __init__(self):
            self.script: dict = {}
            self.detail_for: dict = {}
            self.ran: list[int] = []
            self.run_calls: list[dict] = []
            self.amends: list[Path] = []
            self.amend_rc = 0
            self.amend_exc: Exception | None = None
            self.on_amend = None

    s = Seams()

    async def fake_run(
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
        s.ran.append(milestone_number)
        s.run_calls.append(
            {
                "thread_id": thread_id,
                "model": model,
                "container_name": container_name,
                "timeout": timeout,
                "logger": logger,
                "effort": effort,
                "phase1_effort": phase1_effort,
            }
        )
        detail.update(s.detail_for.get(milestone_number, {}))
        return s.script.get(milestone_number, MilestoneStatus.COMPLETE)

    async def fake_amend(project_path, logger):
        s.amends.append(project_path)
        if s.on_amend is not None:
            s.on_amend(project_path)
        if s.amend_exc is not None:
            raise s.amend_exc
        return s.amend_rc

    monkeypatch.setattr(foreman, "_run_milestone", fake_run)
    monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)
    return s


async def _run(**kwargs):
    args = dict(thread_id=CANON, project_name="proj", model="m", effort="high")
    args.update(kwargs)
    return await foreman.run_foreman(**args)


# --------------------------------------------------------------------------- tests


class TestMilestoneStatus:
    def test_milestone_status_members(self):
        assert MilestoneStatus.COMPLETE == "complete"
        assert MilestoneStatus.PHASE1_FAILED == "phase1_failed"
        assert MilestoneStatus.PHASE2_FAILED == "phase2_failed"
        assert MilestoneStatus.TIMEOUT == "timeout"
        assert MilestoneStatus.PAUSED_USAGE_LIMIT == "paused_usage_limit"
        assert len(MilestoneStatus) == 5
        assert "PHASE3_PENDING" not in MilestoneStatus.__members__


class TestResolveProjectRoot:
    def test_env_var_priority(self, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "/custom/root")
        assert foreman._resolve_project_root() == Path("/custom/root")

    def test_empty_env_is_ignored(self, monkeypatch):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert foreman._resolve_project_root() == Path.cwd()

    def test_app_root_priority(self, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: True)
        assert foreman._resolve_project_root() == Path("/app")

    def test_cwd_fallback(self, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_app_root_exists", lambda: False)
        assert foreman._resolve_project_root() == Path.cwd()


class TestResolvePhase1Model:
    def test_explicit_milestone_key(self):
        assert resolve_phase1_model(1, "p1", {1: "m1", "default": "def"}, "model") == "m1"

    def test_default_map_fallback(self):
        assert resolve_phase1_model(2, "p1", {1: "m1", "default": "def"}, "model") == "def"

    def test_uniform_phase1_override_fallback(self):
        assert resolve_phase1_model(2, "p1", {}, "model") == "p1"

    def test_model_fallback(self):
        assert resolve_phase1_model(2, None, {}, "model") == "model"
        assert resolve_phase1_model(2, None, None, "model") == "model"

    def test_none_value_in_map_falls_through(self):
        assert resolve_phase1_model(5, None, {5: None, "default": None}, "m") == "m"
        assert resolve_phase1_model(5, "p1", {5: None, "default": None}, "m") == "p1"
        assert resolve_phase1_model(5, "p1", {5: None, "default": "d"}, "m") == "d"


class TestResolvePhase1Effort:
    def test_precedence(self):
        assert resolve_phase1_effort("low", "high") == "low"
        assert resolve_phase1_effort(None, "high") == "high"
        assert resolve_phase1_effort(None, None) is None


class TestDiscoverMilestones:
    def test_whole_filename_regex_and_sorting(self, tmp_path):
        d = tmp_path / "ms"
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

    def test_numeric_not_lexicographic_sort(self, tmp_path):
        d = tmp_path / "ms"
        d.mkdir()
        for n in (10, 2, 1):
            (d / f"MILESTONE_{n}.md").write_text("x")
        assert [n for n, _ in discover_milestones(d)] == [1, 2, 10]

    def test_return_shape(self, tmp_path):
        d = tmp_path / "ms"
        d.mkdir()
        (d / "MILESTONE_1.md").write_text("x")
        result = discover_milestones(d)
        assert isinstance(result, list) and result
        for item in result:
            assert isinstance(item, tuple)
            assert isinstance(item[0], int)
            assert isinstance(item[1], Path)

    def test_cursor_filtering(self, tmp_path):
        project = _make_project(tmp_path)
        milestones = project / ".ai" / "milestones"
        _write_raw_state(project, {"last_processed_milestone": 2})
        assert discover_milestones(milestones, project_path=project) == [
            (3, milestones / "MILESTONE_3.md")
        ]
        assert len(discover_milestones(milestones)) == 3

    def test_string_cursor_ignored(self, tmp_path):
        project = _make_project(tmp_path)
        milestones = project / ".ai" / "milestones"
        _write_raw_state(project, {"last_processed_milestone": "2"})
        assert [n for n, _ in discover_milestones(milestones, project_path=project)] == [1, 2, 3]


class TestStateFileWrites:
    def test_a_failed_replace_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
        project = tmp_path / "p"
        foreman._write_state(project, {"last_processed_milestone": 1})

        def boom(src, dst):
            raise OSError("replace failed")

        with monkeypatch.context() as m:
            m.setattr(foreman.os, "replace", boom)
            with pytest.raises(OSError):
                foreman._write_state(project, {"last_processed_milestone": 2})
        assert foreman._read_state(project) == {"last_processed_milestone": 1}

        foreman._write_state(project, {"last_processed_milestone": 3})
        assert foreman._read_state(project) == {"last_processed_milestone": 3}
        assert sorted(p.name for p in (project / ".ai").iterdir()) == ["foreman_state.json"]

    def test_a_bool_is_never_a_cursor_or_a_review_milestone(self, tmp_path):
        project = tmp_path / "p"
        _write_raw_state(
            project,
            {
                "last_processed_milestone": True,
                "operator_review": {"milestone": True, "summary": "s"},
            },
        )
        assert foreman._read_cursor(project) is None
        assert foreman._read_operator_review(project) is None

    def test_read_state_missing_and_non_object(self, tmp_path):
        project = tmp_path / "p"
        assert foreman._read_state(project) == {}
        _write_raw_state(project, [1, 2])
        assert foreman._read_state(project) == {}

    def test_read_state_invalid_json_propagates(self, tmp_path):
        project = tmp_path / "p"
        _state_path(project).parent.mkdir(parents=True)
        _state_path(project).write_text("{not json")
        with pytest.raises(json.JSONDecodeError):
            foreman._read_state(project)


class TestRunForemanValidationAndPaths:
    async def test_missing_project_directory_raises(self, root, repos, events, seams):
        with pytest.raises(FileNotFoundError, match="project directory not found"):
            await _run()

    async def test_missing_milestones_directory_raises(self, root, repos, events, seams):
        (root / "data" / "proj").mkdir(parents=True)
        with pytest.raises(FileNotFoundError, match="milestones directory not found"):
            await _run()

    async def test_database_sits_at_framework_root(self, root, repos, events, seams):
        _make_project(root, numbers=(1,))
        assert await _run() == 0
        (repo,) = repos.instances
        assert repo.given_db_path == str((root / "data" / "threads.db").absolute())
        assert repo.closed is True

    async def test_repo_closed_when_milestone_raises(self, root, repos, events, monkeypatch):
        _make_project(root, numbers=(1,))

        async def raising(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(foreman, "_run_milestone", raising)
        with pytest.raises(RuntimeError, match="boom"):
            await _run()
        (repo,) = repos.instances
        assert repo.closed is True

    async def test_empty_milestone_list_exits_0(self, root, repos, events, seams, capsys):
        _make_project(root, numbers=())
        assert await _run() == 0
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"

    async def test_all_filtered_milestones_exit_0(self, root, repos, events, seams, capsys):
        project = _make_project(root, numbers=(1, 2))
        _write_raw_state(project, {"last_processed_milestone": 2})
        assert await _run() == 0
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert seams.ran == []

    async def test_events_land_in_the_thread_rows_uuid_file(self, root, repos, events, seams):
        assert UPPER != CANON
        _make_project(root, numbers=(1,))
        assert await _run(thread_id=UPPER) == 0
        assert [e["thread_id"] for e in events] == [CANON, CANON]
        assert [e["event_type"] for e in events] == [
            foreman.observability.MILESTONE_START,
            foreman.observability.MILESTONE_END,
        ]

    async def test_read_thread_by_canonical_uuid(self, root, repos, events, seams, caplog):
        assert UPPER != CANON
        _make_project(root, numbers=(1,))
        repos.seed = [CANON]
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await _run(thread_id=UPPER) == 0
        (repo,) = repos.instances
        assert repo.creates == 0
        assert repo.rows_at_close == [CANON]
        assert not [r for r in caplog.records if "not found" in r.getMessage()]

    async def test_missing_thread_row_is_inserted_with_warning(
        self, root, repos, events, seams, caplog
    ):
        _make_project(root, numbers=(1,))
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await _run() == 0
        (repo,) = repos.instances
        assert repo.rows_at_close == [CANON]
        assert repo.statuses == ["complete"]
        assert any("not found in" in r.getMessage() for r in caplog.records)

    async def test_start_and_end_payloads_are_flat(self, root, repos, events, seams):
        _make_project(root, numbers=(7,))
        seams.detail_for[7] = {"phase": 2}
        assert await _run(phase1_model="p1", phase1_effort="low", container_name="c") == 0
        start, end = events
        assert start["payload"]["milestone_index"] == 7
        assert start["payload"]["milestone_name"] == "MILESTONE_7"
        assert end["payload"]["milestone_index"] == 7
        assert end["payload"]["milestone_name"] == "MILESTONE_7"
        assert "milestone_number" not in start["payload"]
        assert start["payload"] == {
            "milestone_index": 7,
            "milestone_name": "MILESTONE_7",
            "container": "c",
            "model": "m",
            "phase1_model": "p1",
            "effort": "high",
            "phase1_effort": "low",
        }
        assert end["payload"]["status"] == "complete"
        assert isinstance(end["payload"]["duration_seconds"], float)
        assert end["payload"]["phase"] == 2
        assert start["project_path"] == str(root / "data" / "proj")

    async def test_defaults_resolved_once_and_passed_to_seam(
        self, root, repos, events, seams, monkeypatch
    ):
        _make_project(root, numbers=(1,))
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
        assert await foreman.run_foreman(CANON, "proj", timeout=9) == 0
        (call,) = seams.run_calls
        assert call["model"] == "cfg-model"
        assert call["effort"] is None
        assert call["container_name"] == "proj-delta-1"
        assert call["timeout"] == 9
        assert call["thread_id"] == CANON
        assert call["logger"] is foreman.logger


class TestRunForemanFailurePaths:
    @pytest.mark.parametrize(
        "failing",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_failure_returns_1_and_freezes_cursor(
        self, root, repos, events, seams, failing
    ):
        project = _make_project(root, numbers=(1, 2, 3))
        seams.script[2] = failing
        seams.detail_for[2] = {"phase": 1, "returncode": 3}
        assert await _run() == 1
        assert seams.ran == [1, 2]
        assert _read_raw_state(project)["last_processed_milestone"] == 1
        (repo,) = repos.instances
        assert repo.statuses == ["complete", failing.value]
        assert len(seams.amends) == 1
        end = events[-1]
        assert end["payload"]["status"] == failing.value
        assert end["payload"]["phase"] == 1 and end["payload"]["returncode"] == 3

    @pytest.mark.parametrize(
        "failing",
        [MilestoneStatus.PHASE1_FAILED, MilestoneStatus.PHASE2_FAILED, MilestoneStatus.TIMEOUT],
    )
    async def test_first_milestone_failure_writes_no_cursor_and_no_amend(
        self, root, repos, events, seams, failing
    ):
        project = _make_project(root, numbers=(1, 2))
        seams.script[1] = failing
        assert await _run() == 1
        assert seams.ran == [1]
        assert not _state_path(project).exists()
        assert seams.amends == []
        (repo,) = repos.instances
        assert repo.statuses == [failing.value]


class TestRunForemanPausePath:
    async def test_status_persisted_and_no_amendment(self, root, repos, events, seams):
        project = _make_project(root, numbers=(1, 2))
        seams.script[1] = MilestoneStatus.PAUSED_USAGE_LIMIT
        assert await _run() == 2
        assert seams.ran == [1]
        assert not _state_path(project).exists()
        assert seams.amends == []
        (repo,) = repos.instances
        assert repo.statuses == ["paused_usage_limit"]
        assert events[-1]["payload"]["status"] == "paused_usage_limit"


class TestFailingAmendmentIsNonFatal:
    async def test_nonzero_warns_and_continues(self, root, repos, events, seams, caplog):
        _make_project(root, numbers=(1, 2))
        seams.amend_rc = 7
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await _run() == 0
        assert seams.ran == [1, 2]
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "commit amendment for milestone 1 exited 7 — continuing" in messages
        assert "commit amendment for milestone 2 exited 7 — continuing" in messages

    async def test_exception_warns_and_continues(self, root, repos, events, seams, caplog):
        _make_project(root, numbers=(1, 2))
        seams.amend_exc = RuntimeError("git failure")
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await _run() == 0
        assert seams.ran == [1, 2]
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        for n in (1, 2):
            assert (
                f"commit amendment for milestone {n} raised RuntimeError('git failure') — continuing"
                in messages
            )


class TestCursorWrittenBeforeAmend:
    async def test_cursor_written_before_amend(self, root, repos, events, seams):
        project = _make_project(root, numbers=(1, 2))
        seen: list[int] = []
        seams.on_amend = lambda p: seen.append(_read_raw_state(p)["last_processed_milestone"])
        assert await _run() == 0
        assert seen == [1, 2]


class TestStateFileReadModifyWrite:
    async def test_state_file_preserves_unrelated_keys(self, root, repos, events, seams):
        project = _make_project(root, numbers=(1, 2, 3))
        _write_raw_state(project, {"custom_key": "preserved", "phase3_pending": 1})
        assert await _run() == 0
        state = _read_raw_state(project)
        assert state["custom_key"] == "preserved"
        assert state["phase3_pending"] == 1
        assert state["last_processed_milestone"] == 3


class TestOperatorReview:
    async def test_operator_review_pause_at_complete(self, root, repos, events, seams, caplog):
        project = _make_project(root, numbers=(1, 2))
        seams.detail_for[1] = {"operator_review": "review needed"}
        with caplog.at_level(logging.INFO, logger=FOREMAN_LOGGER):
            assert await _run() == 2
        assert seams.ran == [1]
        assert len(seams.amends) == 1
        state = _read_raw_state(project)
        assert state["last_processed_milestone"] == 1
        assert state["operator_review"] == {"milestone": 1, "summary": "review needed"}
        (repo,) = repos.instances
        assert repo.statuses[-1] == "complete"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].getMessage() == (
            "===== FOREMAN PAUSED (operator review) — milestone 1 ===== review needed. "
            "Milestone 1 is committed and the cursor advanced; read .ai/RETROSPECTIVE.md § "
            '"Operator Review Requested" for milestone 1, act, and re-run the Foreman to '
            "resume from milestone 2. ======"
        )
        assert events[-1]["payload"]["operator_review"] == "review needed"

    async def test_operator_review_acknowledged_resume(
        self, root, repos, events, seams, caplog
    ):
        project = _make_project(root, numbers=(1, 2, 3))
        _write_raw_state(
            project,
            {
                "last_processed_milestone": 1,
                "operator_review": {"milestone": 1, "summary": "s"},
            },
        )
        with caplog.at_level(logging.INFO, logger=FOREMAN_LOGGER):
            assert await _run() == 0
        assert "Resuming past operator review requested at milestone 1" in [
            r.getMessage() for r in caplog.records
        ]
        assert seams.ran == [2, 3]
        state = _read_raw_state(project)
        assert "operator_review" not in state
        assert state["last_processed_milestone"] == 3

    async def test_review_acknowledged_at_the_last_milestone_is_cleared_on_resume(
        self, root, repos, events, seams, caplog, capsys
    ):
        project = _make_project(root, numbers=(1, 2))
        _write_raw_state(
            project,
            {
                "last_processed_milestone": 2,
                "operator_review": {"milestone": 2, "summary": "s"},
            },
        )
        with caplog.at_level(logging.INFO, logger=FOREMAN_LOGGER):
            assert await _run() == 0
        assert capsys.readouterr().out == "No unprocessed milestones found. Exiting.\n"
        assert "Resuming past operator review requested at milestone 2" in [
            r.getMessage() for r in caplog.records
        ]
        assert "operator_review" not in _read_raw_state(project)
        assert seams.ran == []

    async def test_unacknowledged_review_is_not_cleared(self, root, repos, events, seams):
        project = _make_project(root, numbers=(1,))
        original = {"operator_review": {"milestone": 1, "summary": "s"}}
        _write_raw_state(project, original)
        seams.script[1] = MilestoneStatus.PHASE1_FAILED
        assert await _run() == 1
        assert _read_raw_state(project) == original


class TestLazyExports:
    def test_new_entries_present_and_absolute(self):
        assert orchestrator._LAZY_IMPORTS["run_foreman"] == "app.orchestrator.foreman"
        assert orchestrator._LAZY_IMPORTS["discover_milestones"] == "app.orchestrator.foreman"
        assert all(v.startswith("app.") for v in orchestrator._LAZY_IMPORTS.values())

    def test_prior_entries_remain(self):
        prior = {
            "init_project": "app.orchestrator.bootstrap",
            "start_target_runtime": "app.orchestrator.bootstrap",
            "BlueprintValidationError": "app.orchestrator.bootstrap",
            "BootstrapError": "app.orchestrator.bootstrap",
            "log_event": "app.orchestrator.observability",
            "MILESTONE_START": "app.orchestrator.observability",
            "MILESTONE_END": "app.orchestrator.observability",
        }
        for key, value in prior.items():
            assert orchestrator._LAZY_IMPORTS[key] == value

    def test_lazy_resolution(self):
        assert orchestrator.run_foreman is foreman.run_foreman
        assert orchestrator.discover_milestones is foreman.discover_milestones


# --------------------------------------------------------------------------- M26: execution body

import asyncio  # noqa: E402
from collections import namedtuple  # noqa: E402

_Rec = namedtuple("_Rec", ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"])
_SUBJECT = "feat: MILESTONE_3 - Test Title"
_LIMIT_MSG = "You've hit your session limit · resets 2pm (America/Merida)"
_MS_LOGGER = "test.m26.milestone"


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def ms(monkeypatch, tmp_path):
    """Drive `_run_milestone` directly: CLI, git helpers and recovery config are faked."""

    class H:
        pass

    h = H()
    h.project = tmp_path / "proj"
    h.project.mkdir()
    h.spec = tmp_path / "MILESTONE_3.md"
    h.spec.write_text("### Milestone 3: Test Title\n", encoding="utf-8")
    h.script = []  # per-CLI-call result, or an exception instance
    h.cli_calls = []
    h.sleep = 0.0
    h.commit_result = (0, _SUBJECT)
    h.verify_result = (True, _SUBJECT)
    h.commits = []
    h.verifies = []
    h.amends = []

    async def fake_cli(prompt, **kwargs):
        h.cli_calls.append({"prompt": prompt, **kwargs})
        if h.sleep and len(h.cli_calls) == 1:
            await asyncio.sleep(h.sleep)
        idx = len(h.cli_calls) - 1
        item = h.script[idx] if idx < len(h.script) else (0, "", "")
        if isinstance(item, BaseException):
            raise item
        return item

    async def fake_commit(project_path, milestone_number, milestone_path, logger):
        h.commits.append((project_path, milestone_number, milestone_path, logger))
        return h.commit_result

    async def fake_verify(project_path, milestone_number):
        h.verifies.append((project_path, milestone_number))
        return h.verify_result

    async def fake_amend(*a, **k):
        h.amends.append(a)
        return 0

    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
    monkeypatch.setattr(foreman.config_loader, "get_recovery_config", lambda: _Rec(0, 1, 1))
    monkeypatch.setattr(foreman, "_run_git_commit", fake_commit)
    monkeypatch.setattr(foreman, "_verify_canonical_commit", fake_verify)
    monkeypatch.setattr(foreman, "_run_git_amend", fake_amend)

    handler = _ListHandler()
    lg = logging.getLogger(_MS_LOGGER)
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    lg.addHandler(handler)
    h.logger = lg
    h.records = handler.records
    h.detail = {}

    async def run(n=3, **over):
        kwargs = dict(
            milestone_number=n,
            milestone_path=h.spec,
            thread_id=CANON,
            project_path=h.project,
            model="run-model",
            phase1_model=None,
            phase1_model_map=None,
            container_name=None,
            timeout=77,
            logger=h.logger,
            detail=h.detail,
        )
        kwargs.update(over)
        return await foreman._run_milestone(**kwargs)

    def msgs(level=None):
        return [r.getMessage() for r in h.records if level is None or r.levelno == level]

    h.run = run
    h.msgs = msgs
    yield h
    lg.removeHandler(handler)


class TestExtractOperatorReview:
    def test_extract_operator_review_cases(self):
        f = foreman._extract_operator_review
        assert f("  OPERATOR REVIEW REQUESTED: foo") == "foo"
        assert f("**OPERATOR REVIEW REQUESTED:**") is None
        assert f("OPERATOR REVIEW REQUESTED: first\nnoise\nOPERATOR REVIEW REQUESTED: second") == "second"
        assert f("OPERATOR REVIEW REQUESTED: " + "a" * 400) == "a" * 300
        assert f("done\nOPERATOR REVIEW REQUESTED:") == "(no summary given)"
        assert f("OPERATOR REVIEW REQUESTED:   ") == "(no summary given)"
        assert f("no sentinel here") is None
        assert f("") is None


class TestRunMilestoneFlow:
    async def test_phase1_failure(self, ms):
        ms.script = [(3, "", "boom")]
        assert await ms.run() == MilestoneStatus.PHASE1_FAILED
        assert ms.detail == {"phase": 1, "returncode": 3}
        assert len(ms.cli_calls) == 1
        assert ms.commits == [] and ms.verifies == []
        assert "MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail='boom'" in ms.msgs(logging.ERROR)

    async def test_phase2_failure(self, ms):
        ms.script = [(0, "ok", ""), (5, "", "bad")]
        assert await ms.run() == MilestoneStatus.PHASE2_FAILED
        assert ms.detail == {"phase": 2, "returncode": 5}
        assert ms.commits == []
        assert "MILESTONE 3 Phase 2 FAILED with exit code 5. stderr_tail='bad'" in ms.msgs(logging.ERROR)

    async def test_clean_run_commits_and_completes(self, ms):
        assert await ms.run() == MilestoneStatus.COMPLETE
        assert ms.detail == {}
        assert len(ms.commits) == 1 and len(ms.verifies) == 1
        assert ms.verifies[0] == (ms.project, 3)
        info = ms.msgs(logging.INFO)
        assert f"MILESTONE 3 committed: {_SUBJECT}" in info
        assert f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {_SUBJECT})" in info

    async def test_phase2_timeout_payload(self, ms):
        ms.script = [(0, "ok", ""), asyncio.TimeoutError()]
        assert await ms.run() == MilestoneStatus.TIMEOUT
        assert ms.detail == {"phase": 2, "returncode": None, "timed_out": True}
        assert any("limit=77s" in m for m in ms.msgs(logging.ERROR))
        assert ms.commits == []

    async def test_git_commit_failure_ends_milestone(self, ms):
        ms.commit_result = (1, "feat: MILESTONE_3 - Example Title")
        assert await ms.run() == MilestoneStatus.PHASE2_FAILED
        assert ms.detail == {
            "reason": "commit_failed",
            "phase": 2,
            "returncode": 1,
            "expected_subject": "feat: MILESTONE_3 - Example Title",
        }
        assert ms.verifies == []
        assert (
            "MILESTONE 3 commit FAILED with exit code 1 "
            "(subject 'feat: MILESTONE_3 - Example Title'). Cursor not advanced."
        ) in ms.msgs(logging.ERROR)

    async def test_written_subject_absent_on_complete(self, ms):
        assert await ms.run() == MilestoneStatus.COMPLETE
        assert "written_subject" not in ms.detail

    async def test_canonical_commit_gate_failure_detail(self, ms):
        ms.script = [(0, "ok", ""), (0, "x\nOPERATOR REVIEW REQUESTED: look here", "")]
        ms.verify_result = (False, "chore: wrong")
        assert await ms.run() == MilestoneStatus.PHASE2_FAILED
        assert ms.detail.pop("operator_review") == "look here"
        assert ms.detail == {
            "phase": 2,
            "returncode": -1,
            "reason": "missing_canonical_commit",
            "written_subject": _SUBJECT,
            "expected_prefix": "feat: MILESTONE_3",
            "head_subject": "chore: wrong",
        }
        assert (
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            "  expected HEAD subject prefix: feat: MILESTONE_3\n"
            "  actual HEAD subject: chore: wrong\n"
            "Cursor not advanced."
        ) in ms.msgs(logging.ERROR)

    async def test_both_phases_receive_the_target_persona_path(self, ms):
        await ms.run()
        expected = str(Path(ms.project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [c["persona_file"] for c in ms.cli_calls] == [expected, expected]

    async def test_phase1_pause_detail_attribution(self, ms):
        ms.script = [(1, _LIMIT_MSG, "")]
        assert await ms.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert ms.detail == {"phase": 1, "returncode": 1, "reason": "usage_limit_pause"}
        assert len(ms.cli_calls) == 1
        assert ms.commits == []

    async def test_phase2_pause_detail_attribution(self, ms):
        ms.script = [(0, "ok", ""), (1, _LIMIT_MSG, "")]
        assert await ms.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        assert ms.detail["phase"] == 2
        assert ms.detail["returncode"] != -1
        assert ms.detail["reason"] == "usage_limit_pause"
        assert "timed_out" not in ms.detail
        assert ms.commits == []

    async def test_no_phase3_executed(self, ms):
        assert await ms.run() == MilestoneStatus.COMPLETE
        assert len(ms.cli_calls) == 2
        assert not any(k.startswith("phase_3") for k in ms.detail)
        assert ms.amends == []

    async def test_phase1_sentinel_is_ignored(self, ms):
        ms.script = [(0, "OPERATOR REVIEW REQUESTED: p1 only", ""), (0, "fine", "")]
        assert await ms.run() == MilestoneStatus.COMPLETE
        assert "operator_review" not in ms.detail

    async def test_operator_review_is_extracted_and_the_commit_still_runs(self, ms):
        ms.script = [(0, "ok", ""), (0, "bye\nOPERATOR REVIEW REQUESTED: check the seam", "")]
        assert await ms.run() == MilestoneStatus.COMPLETE
        assert ms.detail["operator_review"] == "check the seam"
        assert len(ms.commits) == 1 and len(ms.verifies) == 1
        assert "MILESTONE 3 Phase 2 requested operator review: check the seam" in ms.msgs(
            logging.WARNING
        )

    async def test_phase_exit_code_and_duration_lines(self, ms):
        await ms.run()
        info = ms.msgs(logging.INFO)
        for p in (1, 2):
            lines = [m for m in info if m.startswith(f"MILESTONE 3 Phase {p} exit_code=0")]
            assert len(lines) == 1
            assert "duration=" in lines[0]
            assert "stdout_tail=''" in lines[0] and "stderr_tail=''" in lines[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_timeout_line_records_the_limit(self, ms, phase):
        ms.script = [asyncio.TimeoutError()] if phase == 1 else [(0, "ok", ""), asyncio.TimeoutError()]
        assert await ms.run() == MilestoneStatus.TIMEOUT
        assert ms.detail == {"phase": phase, "returncode": None, "timed_out": True}
        timeouts = [
            m
            for m in ms.msgs(logging.ERROR)
            if m.startswith(f"MILESTONE 3 Phase {phase} TIMEOUT after ") and m.endswith("s (limit=77s)")
        ]
        assert len(timeouts) == 1
        assert not any(f"Phase {phase} exit_code=" in m for m in ms.msgs())

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_failing_exit_logs_result_line(self, ms, phase):
        fail = (3, "out", "boom")
        ms.script = [fail] if phase == 1 else [(0, "ok", ""), fail]
        await ms.run()
        lines = [m for m in ms.msgs(logging.INFO) if f"Phase {phase} exit_code=3" in m]
        assert len(lines) == 1
        assert "stdout_tail='out'" in lines[0] and "stderr_tail='boom'" in lines[0]

    @pytest.mark.parametrize("phase", [1, 2])
    async def test_usage_limit_pause_logs_result_line(self, ms, phase):
        pause = (1, _LIMIT_MSG, "")
        ms.script = [pause] if phase == 1 else [(0, "ok", ""), pause]
        assert await ms.run() == MilestoneStatus.PAUSED_USAGE_LIMIT
        lines = [m for m in ms.msgs(logging.INFO) if f"Phase {phase} exit_code=1" in m]
        assert len(lines) == 1
        assert f"stdout_tail={_LIMIT_MSG!r}" in lines[0]

    async def test_tail_bound_on_phase_log(self, ms):
        ms.script = [(3, "", "x" * 400 + "y" * 500)]
        await ms.run()
        assert (
            f"MILESTONE 3 Phase 1 FAILED with exit code 3. stderr_tail={'y' * 500!r}"
        ) in ms.msgs(logging.ERROR)

    async def test_dispatch_line_is_logged_before_the_call(self, ms):
        ms.script = [asyncio.TimeoutError()]
        await ms.run()
        assert "MILESTONE 3 Phase 1 model=run-model effort=default" in ms.msgs(logging.INFO)

    async def test_effort_parameter_threading(self, ms):
        await ms.run(effort="high", phase1_effort="medium")
        assert [c["effort"] for c in ms.cli_calls] == ["medium", "high"]
        assert "MILESTONE 3 Phase 1 model=run-model effort=medium" in ms.msgs(logging.INFO)

        ms.cli_calls.clear()
        await ms.run(effort="low")
        assert [c["effort"] for c in ms.cli_calls] == ["low", "low"]

        ms.cli_calls.clear()
        await ms.run()
        assert [c["effort"] for c in ms.cli_calls] == [None, None]

    async def test_timeout_is_forwarded_to_both_phases(self, ms):
        await ms.run(timeout=123)
        assert [c["timeout"] for c in ms.cli_calls] == [123, 123]

    @pytest.mark.parametrize(
        "over, line_model, models",
        [
            (dict(phase1_model_map={2: "sonnet"}), "sonnet", ["sonnet", "run-model"]),
            (dict(phase1_model="haiku"), "haiku", ["haiku", "run-model"]),
            ({}, "run-model", ["run-model", "run-model"]),
        ],
    )
    async def test_phase1_model_resolution_in_milestone(self, ms, over, line_model, models):
        await ms.run(n=2, **over)
        assert f"MILESTONE 2 Phase 1 model={line_model} effort=default" in ms.msgs(logging.INFO)
        assert [c["model"] for c in ms.cli_calls] == models

    async def test_every_phase_pins_project_path_as_cwd(self, ms):
        await ms.run()
        assert len(ms.cli_calls) == 2
        for call in ms.cli_calls:
            assert call["project_path"] == str(ms.project)
            assert isinstance(call["project_path"], str)

    async def test_caller_logger_threading(self, ms, caplog):
        caplog.set_level(logging.DEBUG)
        await ms.run()
        assert any("MILESTONE 3 Phase 1 model=" in m for m in ms.msgs())
        assert not [
            r
            for r in caplog.records
            if r.name == FOREMAN_LOGGER and "MILESTONE 3 Phase" in r.getMessage()
        ]
        assert ms.commits[0][3] is ms.logger

    async def test_phase1_stdout_and_duration_passed_to_phase2_prompt(self, ms, monkeypatch):
        ms.script = [(0, "PHASE1-STDOUT-MARK", "PHASE1-STDERR-MARK"), (0, "", "")]
        ms.sleep = 0.2
        monkeypatch.setattr(foreman, "_PHASE1_PERF_FLAG_THRESHOLD", 0.01)
        await ms.run()
        prompt2 = ms.cli_calls[1]["prompt"]
        assert "PHASE1-STDOUT-MARK" in prompt2
        assert "PHASE1-STDERR-MARK" not in prompt2
        assert "NOTE: Phase 1 took" in prompt2
        assert "Phase 1 completed in 0.0s" not in prompt2


# --------------------------------------------------------------------------- M27: loop + real body

import inspect  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import typing  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

_REAL_RUN_MILESTONE = foreman._run_milestone
_P = inspect.Parameter


def test_invoke_with_recovery_signature():
    params = inspect.signature(foreman._invoke_with_recovery).parameters
    assert list(params) == [
        "prompt", "project_path", "milestone_number", "phase", "model", "timeout", "recovery", "effort",
    ]
    assert params["prompt"].kind is _P.POSITIONAL_OR_KEYWORD
    for name in list(params)[1:]:
        assert params[name].kind is _P.KEYWORD_ONLY, name
    assert "logger" not in params


def test_run_git_amend_signature():
    sig = inspect.signature(foreman._run_git_amend)
    assert list(sig.parameters) == ["project_path", "logger"]
    assert typing.get_type_hints(foreman._run_git_amend)["return"] is int


def test_foreman_logger_identity():
    assert foreman.logger.name == foreman.__name__
    assert foreman.logger is logging.getLogger(foreman.__name__)
    assert foreman.logger is not logging.getLogger("foreman")


def test_run_milestone_signature():
    params = inspect.signature(_REAL_RUN_MILESTONE).parameters
    assert list(params) == [
        "milestone_number", "milestone_path", "thread_id", "project_path", "model", "phase1_model",
        "phase1_model_map", "container_name", "timeout", "logger", "detail", "effort", "phase1_effort",
    ]
    for name in ("effort", "phase1_effort"):
        assert params[name].kind is _P.KEYWORD_ONLY
        assert params[name].default is None


@pytest.fixture
def live(root, monkeypatch):
    """Real `run_foreman` + real `_run_milestone`; only the CLI, recovery config and git helpers are patched."""

    class H:
        pass

    h = H()
    h.script = {}  # (milestone, phase) -> (rc, stdout, stderr); default (0, "", "")
    h.cli_calls = []
    h.run_calls = []
    h.commit = AsyncMock(return_value=(0, "feat: MILESTONE_1 - T"))
    h.verify = AsyncMock(return_value=(True, "feat: MILESTONE_1 - T"))
    h.amend = AsyncMock(return_value=0)

    async def fake_cli(prompt, **kwargs):
        n = int(re.search(r"Milestone (\d+)", prompt).group(1))
        phase = 1 if "Implement all technical tasks" in prompt else 2
        h.cli_calls.append({"milestone": n, "phase": phase, **kwargs})
        return h.script.get((n, phase), (0, "", ""))

    async def spy(*args, **kwargs):
        h.run_calls.append((args, kwargs))
        return await _REAL_RUN_MILESTONE(*args, **kwargs)

    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
    monkeypatch.setattr(foreman.config_loader, "get_recovery_config", lambda: _Rec(0, 1, 1))
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_model", lambda: "cfg-model")
    monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: None)
    monkeypatch.setattr(foreman, "_run_git_commit", h.commit)
    monkeypatch.setattr(foreman, "_verify_canonical_commit", h.verify)
    monkeypatch.setattr(foreman, "_run_git_amend", h.amend)
    monkeypatch.setattr(foreman, "_run_milestone", spy)
    return h


def _jsonl_events(root: Path, thread: str = CANON, name: str = "proj") -> list[dict]:
    path = root / "data" / name / ".claude" / f"{thread}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _db_uuids(root: Path) -> list[str]:
    conn = sqlite3.connect(str(root / "data" / "threads.db"))
    try:
        return [r[0] for r in conn.execute("SELECT uuid FROM threads")]
    finally:
        conn.close()


class TestReadMissPersistence:
    """File-backed `tmp_path` DB (explicit carve-out): the property is cross-connection persistence."""

    async def test_read_miss_row_is_visible_to_a_second_connection(self, tmp_path, live, monkeypatch):
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        _make_project(tmp_path, numbers=(1,))
        assert await foreman.run_foreman(CANON, "proj") == 0
        repo2 = foreman.persistence.ThreadRepository(db_path=str(tmp_path / "data" / "threads.db"))
        try:
            thread = await repo2.read(CANON)
            assert thread is not None
            assert thread.status == "complete"
        finally:
            await repo2.close()

    async def test_upper_case_uuid_is_stored_canonical_and_not_duplicated(
        self, tmp_path, live, caplog, monkeypatch
    ):
        assert UPPER != CANON
        monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        monkeypatch.setattr(foreman, "_resolve_project_root", lambda: tmp_path)
        _make_project(tmp_path, numbers=(1,))
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await foreman.run_foreman(UPPER, "proj") == 0
        assert [r for r in caplog.records if "not found" in r.getMessage()]
        assert _db_uuids(tmp_path) == [CANON]
        repo2 = foreman.persistence.ThreadRepository(db_path=str(tmp_path / "data" / "threads.db"))
        try:
            assert await repo2.read(CANON) is not None
        finally:
            await repo2.close()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=FOREMAN_LOGGER):
            assert await foreman.run_foreman(UPPER, "proj") == 0
        assert not [r for r in caplog.records if "not found" in r.getMessage()]
        assert _db_uuids(tmp_path) == [CANON]


class TestTimeoutPropagation:
    async def test_timeout_reaches_invoke_claude_cli_for_both_phases(self, root, live):
        _make_project(root, numbers=(1,))
        assert await foreman.run_foreman(CANON, "proj", timeout=123) == 0
        assert [c["timeout"] for c in live.cli_calls] == [123, 123]


class TestRunWideModel:
    async def test_no_phase_reaches_the_cli_with_model_none(self, root, live):
        _make_project(root, numbers=(1,))
        assert await foreman.run_foreman(CANON, "proj", model=None) == 0
        assert [c["phase"] for c in live.cli_calls] == [1, 2]
        assert [c["model"] for c in live.cli_calls] == ["cfg-model", "cfg-model"]


class TestRealFlowThroughRunForeman:
    async def test_failure_detail_reaches_milestone_end(self, root, live):
        _make_project(root, numbers=(1, 2))
        live.script[(2, 1)] = (9, "", "err")
        assert await foreman.run_foreman(CANON, "proj") == 1
        end = _jsonl_events(root)[-1]
        assert end["event_type"] == foreman.observability.MILESTONE_END
        assert end["milestone_index"] == 2
        assert end["status"] == "phase1_failed"
        assert end["phase"] == 1
        assert end["returncode"] == 9
        repo2 = foreman.persistence.ThreadRepository(db_path=str(root / "data" / "threads.db"))
        try:
            thread = await repo2.read(CANON)
            assert thread is not None and thread.status == "phase1_failed"
        finally:
            await repo2.close()


class TestDispatchAndEvents:
    async def test_defaults_and_seam_arguments(self, root, live):
        _make_project(root, numbers=(1,))
        assert (
            await foreman.run_foreman(
                CANON, "proj", timeout=99, phase1_model="p1", phase1_model_map={1: "mapped"}, phase1_effort="low"
            )
            == 0
        )
        ((args, kwargs),) = live.run_calls
        assert len(args) == 11
        assert args[0] == 1
        assert args[1] == root / "data" / "proj" / ".ai" / "milestones" / "MILESTONE_1.md"
        assert args[2] == CANON
        assert args[3] == root / "data" / "proj"
        assert args[4:9] == ("cfg-model", "p1", {1: "mapped"}, "proj-delta-1", 99)
        assert args[9] is foreman.logger
        assert isinstance(args[10], dict)
        assert kwargs == {"effort": None, "phase1_effort": "low"}

    async def test_milestone_events_payloads(self, root, live):
        _make_project(root, numbers=(4,))
        live.script[(4, 2)] = (7, "", "bad")
        assert await foreman.run_foreman(CANON, "proj", model="m", effort="high", container_name="c") == 1
        start, end = _jsonl_events(root)
        assert start["event_type"] == foreman.observability.MILESTONE_START
        assert end["event_type"] == foreman.observability.MILESTONE_END
        assert start["milestone_index"] == 4
        assert start["milestone_name"] == "MILESTONE_4"
        assert start["container"] == "c"
        assert (start["model"], start["phase1_model"]) == ("m", "m")
        assert (start["effort"], start["phase1_effort"]) == ("high", "high")
        assert "milestone_number" not in start
        assert end["status"] == "phase2_failed"
        assert end["phase"] == 2
        assert end["returncode"] == 7
        assert isinstance(end["duration_seconds"], float)
        assert len(live.run_calls) == 1

    async def test_effort_resolution_through_the_loop(self, root, live, monkeypatch):
        _make_project(root, numbers=(1,))
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        assert await foreman.run_foreman(CANON, "proj", phase1_effort="low") == 0
        start = _jsonl_events(root)[0]
        assert start["effort"] == "xhigh"
        assert start["phase1_effort"] == "low"
        ((_args, kwargs),) = live.run_calls
        assert kwargs == {"effort": "xhigh", "phase1_effort": "low"}

    async def test_start_payload_records_resolved_values(self, root, live, monkeypatch):
        _make_project(root, numbers=(1,))
        monkeypatch.setattr(foreman.config_loader, "get_default_claude_effort", lambda: "xhigh")
        assert await foreman.run_foreman(CANON, "proj", model="run-model") == 0
        start = _jsonl_events(root)[0]
        assert start["phase1_effort"] == "xhigh"
        assert start["phase1_model"] == "run-model"


class TestPauseAndGateThroughLoop:
    async def test_phase2_pause_through_the_loop(self, root, live):
        project = _make_project(root, numbers=(1,))
        live.script[(1, 2)] = (1, "", _LIMIT_MSG)
        assert await foreman.run_foreman(CANON, "proj") == 2
        end = _jsonl_events(root)[-1]
        assert end["event_type"] == foreman.observability.MILESTONE_END
        assert end["status"] == "paused_usage_limit"
        assert end["phase"] == 2
        assert end["reason"] == "usage_limit_pause"
        assert end["returncode"] != -1
        assert not _state_path(project).exists()
        live.commit.assert_not_awaited()
        live.amend.assert_not_awaited()

    async def test_green_milestone_through_the_loop(self, root, live):
        project = _make_project(root, numbers=(1,))
        assert await foreman.run_foreman(CANON, "proj") == 0
        assert len(live.cli_calls) == 2
        end = _jsonl_events(root)[-1]
        assert end["status"] == "complete"
        assert not [k for k in end if k.startswith("phase_3")]
        assert _read_raw_state(project)["last_processed_milestone"] == 1

    async def test_canonical_commit_gate_failure_through_the_loop(self, root, live, caplog, monkeypatch):
        project = _make_project(root, numbers=(1,))
        failing = AsyncMock(return_value=(False, "chore: something else"))
        monkeypatch.setattr(foreman, "_verify_canonical_commit", failing)
        with caplog.at_level(logging.ERROR, logger=FOREMAN_LOGGER):
            assert await foreman.run_foreman(CANON, "proj") == 1
        failing.assert_awaited_once()
        assert not _state_path(project).exists()
        end = _jsonl_events(root)[-1]
        assert end["phase"] == 2
        assert end["returncode"] == -1
        assert end["reason"] == "missing_canonical_commit"
        assert end["expected_prefix"] == "feat: MILESTONE_1"
        assert end["head_subject"] == "chore: something else"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("PHASE 2 COMPLETION CHECK: FAILED" in m for m in errors)
        assert any("Cursor not advanced." in m for m in errors)
        live.amend.assert_not_awaited()

    async def test_completed_milestone_amends_once_with_the_module_logger(self, root, live):
        _make_project(root, numbers=(1,))
        assert await foreman.run_foreman(CANON, "proj") == 0
        live.amend.assert_awaited_once()
        project_arg, logger_arg = live.amend.await_args.args
        assert project_arg == root / "data" / "proj"
        assert logger_arg is foreman.logger
