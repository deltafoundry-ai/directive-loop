"""Tests for the planning CLI (scripts/plan.py)."""

import ast
import asyncio
import importlib.util
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.core.agents.engineering as engineering
import app.core.llm_factory as llm_factory
import app.core.persistence as core_persistence
from app.core.persistence import Thread, ThreadRepository

PLAN_PATH = Path(__file__).resolve().parents[1] / "scripts" / "plan.py"

_spec = importlib.util.spec_from_file_location("plan_cli", PLAN_PATH)
assert _spec is not None and _spec.loader is not None
plan_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plan_cli)

CANONICAL_REGEX = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch(monkeypatch):
    switch = MagicMock(name="log_calls_to_stderr")
    monkeypatch.setattr(llm_factory, "log_calls_to_stderr", switch)
    return switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "d.md"
    path.write_text("# Directive\n\nBuild the thing.\n", encoding="utf-8")
    return path


def _fake_agent_class():
    agent = MagicMock()
    agent.execute = AsyncMock(return_value={})
    return MagicMock(return_value=agent), agent


class TestDryRun:
    def test_does_not_construct_thread_repository(self, directive, log_switch, capsys):
        with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls, \
                patch.object(engineering, "LSEAgent") as agent_cls, \
                patch.object(llm_factory, "create_llm_client") as client:
            code = asyncio.run(plan_cli.run_dry_run(str(directive), "demo"))
        assert code == 0
        repo_cls.assert_not_called()
        agent_cls.assert_not_called()
        client.assert_not_called()
        log_switch.assert_not_called()
        out = capsys.readouterr().out
        assert "Thread:" not in out
        assert out == (
            f"[DRY RUN] Project: demo\n[DRY RUN] Directive: {directive.absolute()}\n"
        )

    def test_dry_run_creates_milestones_dir(self, directive, framework_root):
        asyncio.run(plan_cli.run_dry_run(str(directive), "demo"))
        assert (framework_root / "data" / "demo" / ".ai" / "milestones").is_dir()


class TestPlanningWorkflow:
    def test_agent_constructed_once_and_executed_with_thread_state(self, directive, log_switch, capsys):
        agent_cls, agent = _fake_agent_class()
        with patch.object(engineering, "LSEAgent", agent_cls):
            code = asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo"))
        assert code == 0
        agent_cls.assert_called_once_with()
        agent.execute.assert_awaited_once()
        state = agent.execute.await_args.args[0]
        thread = state["metadata"]["thread"]
        assert isinstance(thread, Thread)
        assert state["metadata"]["thread_uuid"] == thread.UUID
        log_switch.assert_called_once_with()
        assert capsys.readouterr().out == f"Thread: {thread.UUID}\n"

    def test_emitted_uuid_roundtrips_against_persisted_value(self, directive, framework_root, capsys):
        agent_cls, _ = _fake_agent_class()
        with patch.object(engineering, "LSEAgent", agent_cls):
            assert asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo")) == 0
        emitted = capsys.readouterr().out.strip().removeprefix("Thread: ")
        db = framework_root / "data" / "threads.db"
        assert db.is_file()

        async def read(uuid):
            repo = ThreadRepository(db_path=str(db))
            try:
                return await repo.read(uuid)
            finally:
                await repo.close()

        found = asyncio.run(read(emitted))
        assert found is not None and found.UUID == emitted
        # negative controls: an inline, unpersisted Thread() and a modified UUID miss
        assert asyncio.run(read(Thread().UUID)) is None
        assert asyncio.run(read(emitted + "x")) is None

    @pytest.mark.parametrize("agent_raises", [False, True])
    def test_close_called_on_success_and_agent_error(self, directive, agent_raises):
        agent_cls, agent = _fake_agent_class()
        if agent_raises:
            agent.execute = AsyncMock(side_effect=RuntimeError("agent failed"))
        repo = MagicMock()
        repo.create = AsyncMock(return_value=Thread())
        repo.close = MagicMock(return_value=asyncio.sleep(0))
        with patch.object(engineering, "LSEAgent", agent_cls), \
                patch.object(plan_cli.persistence, "ThreadRepository", return_value=repo):
            if agent_raises:
                with pytest.raises(RuntimeError, match="agent failed"):
                    asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo"))
            else:
                assert asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo")) == 0
        assert repo.close.call_args_list == [call()]

    def test_repository_constructor_failure_propagates(self, directive):
        agent_cls, _ = _fake_agent_class()
        with patch.object(engineering, "LSEAgent", agent_cls), \
                patch.object(plan_cli.persistence, "ThreadRepository", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo"))
        agent_cls.assert_not_called()

    def test_repository_uses_threads_db_path(self, directive, framework_root):
        agent_cls, _ = _fake_agent_class()
        repo = MagicMock()
        repo.create = AsyncMock(return_value=Thread())
        repo.close = AsyncMock()
        with patch.object(engineering, "LSEAgent", agent_cls), \
                patch.object(plan_cli.persistence, "ThreadRepository", return_value=repo) as repo_cls:
            asyncio.run(plan_cli.run_planning_workflow(str(directive), "demo"))
        repo_cls.assert_called_once_with(db_path=str(framework_root / "data" / "threads.db"))


class TestCoroutines:
    @pytest.mark.parametrize("name", ["run_dry_run", "run_planning_workflow", "main"])
    def test_entry_points_are_coroutines(self, name):
        assert inspect.iscoroutinefunction(getattr(plan_cli, name))


class TestResolution:
    @pytest.mark.parametrize("env", ["unset", ""])
    def test_app_tier(self, monkeypatch, tmp_path, env):
        if env == "unset":
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")

    @pytest.mark.parametrize("env", ["unset", ""])
    def test_cwd_tier(self, monkeypatch, tmp_path, env):
        if env == "unset":
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT", raising=False)
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", env)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_env_tier_wins_over_app_root(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path / "root"))
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == tmp_path / "root" / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "root" / "data"

    def test_app_root_exists_in_container(self):
        assert Path("/app").exists() is True
        assert plan_cli._app_root_exists() is True


class TestValidation:
    def test_missing_directive_before_regex_and_no_dirs(self, tmp_path, framework_root):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path / "nope.md"), "..")
        assert not (framework_root / "data").exists()

    def test_directory_is_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(str(tmp_path), "demo")

    @pytest.mark.parametrize(
        "name",
        ["..", ".", "...", ".hidden", "a..b", "name\n", "", "a/b", "a\\b", "a b", "a:b", "../x"],
    )
    def test_invalid_names(self, directive, name):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(str(directive), name)

    @pytest.mark.parametrize("name", ["demo", "dl-55-1", "a.b", "A_b-c.d", "9"])
    def test_valid_names(self, directive, name):
        plan_cli.validate_inputs(str(directive), name)

    def test_canonical_regex(self):
        assert plan_cli.PROJECT_NAME_PATTERN == CANONICAL_REGEX
        assert plan_cli._PROJECT_NAME_RE.pattern == CANONICAL_REGEX

    def test_main_missing_directive(self, tmp_path, framework_root, capsys):
        missing = tmp_path / "gone.md"
        code = asyncio.run(plan_cli.main(["--directive", str(missing), "--build", "demo"]))
        assert code == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert not (framework_root / "data" / "demo").exists()

    def test_main_invalid_name_raises(self, directive):
        with pytest.raises(ValueError):
            asyncio.run(plan_cli.main(["--directive", str(directive), "--build", ".."]))

    def test_main_unexpected_error_prints_traceback(self, directive, capsys):
        agent_cls, agent = _fake_agent_class()
        agent.execute = AsyncMock(side_effect=KeyError("kaboom"))
        with patch.object(engineering, "LSEAgent", agent_cls):
            code = asyncio.run(plan_cli.main(["--directive", str(directive), "--build", "demo"]))
        assert code == 1
        assert "Traceback" in capsys.readouterr().err

    def test_main_dispatches_dry_run(self, directive, capsys):
        code = asyncio.run(plan_cli.main(["--directive", str(directive), "--build", "demo", "--dry-run"]))
        assert code == 0
        assert "[DRY RUN] Project: demo" in capsys.readouterr().out


class TestBootstrapAndContext:
    def test_bootstrap_returns_milestones_dir(self, framework_root):
        result = plan_cli.bootstrap_project_directory("demo")
        assert result == framework_root / "data" / "demo" / ".ai" / "milestones"
        assert result.is_dir()

    def test_relative_directive_becomes_absolute(self, directive, monkeypatch):
        monkeypatch.chdir(directive.parent)
        context = plan_cli.load_context("demo", "d.md")
        assert Path(context["directive_path"]).is_absolute()
        assert context["directive_path"] == str(directive.absolute())

    def test_project_root_is_a_path(self, directive, tmp_path):
        context = plan_cli.load_context("demo", str(directive))
        assert context["project_root"] == tmp_path / "data" / "demo"
        assert isinstance(context["project_root"], Path)
        assert context["project_name"] == "demo"

    def test_directive_kept_as_read(self, tmp_path):
        path = tmp_path / "x.md"
        path.write_text("# Directive\n\nBuild the thing.\n", encoding="utf-8")
        assert plan_cli.load_context("demo", str(path))["directive"] == "# Directive\n\nBuild the thing.\n"


class TestInitializeGraphState:
    def test_exact_five_key_dict(self, tmp_path):
        thread = Thread(UUID="AbCdEf-Mixed-Case")
        context = {
            "project_name": "demo",
            "project_root": tmp_path / "data" / "demo",
            "directive": "the directive",
            "directive_path": "/x/d.md",
        }
        state = plan_cli.initialize_graph_state(context, thread)
        assert state == {
            "agent_name": "lead_systems_engineer",
            "directive": "the directive",
            "project_context": str(tmp_path / "data" / "demo"),
            "milestones_content": [],
            "metadata": {
                "thread": thread,
                "directive_path": "/x/d.md",
                "thread_uuid": "AbCdEf-Mixed-Case",
            },
        }
        assert isinstance(state["project_context"], str)
        assert "messages" not in state

    def test_does_not_construct_repository(self, tmp_path):
        with patch.object(plan_cli.persistence, "ThreadRepository") as repo_cls:
            plan_cli.initialize_graph_state({"project_root": tmp_path}, Thread())
        repo_cls.assert_not_called()


class TestParseArguments:
    def test_flags(self, directive):
        args = plan_cli.parse_arguments(["--directive", str(directive), "--build", "demo", "--dry-run"])
        assert (args.directive, args.build, args.dry_run) == (str(directive), "demo", True)

    def test_dry_run_defaults_false(self, directive):
        assert plan_cli.parse_arguments(["--directive", str(directive), "--build", "x"]).dry_run is False

    def test_project_refused(self, directive, capsys):
        with pytest.raises(SystemExit) as info:
            plan_cli.parse_arguments(["--directive", str(directive), "--project", "demo"])
        assert info.value.code == 2
        assert capsys.readouterr().err.rstrip("\n").endswith("did you mean --build demo?")

    def test_project_refused_before_validation(self, tmp_path, framework_root, capsys):
        with pytest.raises(SystemExit) as info:
            asyncio.run(plan_cli.main(["--directive", str(tmp_path / "nope.md"), "--project", "demo"]))
        assert info.value.code == 2
        assert not (framework_root / "data").exists()

    def test_missing_required(self):
        for argv in ([], ["--directive", "x"], ["--build", "x"]):
            with pytest.raises(SystemExit) as info:
                plan_cli.parse_arguments(argv)
            assert info.value.code == 2

    def test_help_lists_build(self, capsys):
        with pytest.raises(SystemExit) as info:
            plan_cli.parse_arguments(["--help"])
        assert info.value.code == 0
        out = capsys.readouterr().out
        assert re.search(r"^  (?:-\w, )?--build(?![\w-])", out, re.MULTILINE)


class TestModuleStructure:
    @staticmethod
    def _tree():
        return ast.parse(PLAN_PATH.read_text(encoding="utf-8"))

    @staticmethod
    def _is_path_insert(stmt):
        return (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and ast.unparse(stmt.value.func) == "sys.path.insert"
        )

    def test_path_inserts_are_unconditional_top_level_before_app_imports(self):
        body = self._tree().body
        inserts = [i for i, s in enumerate(body) if self._is_path_insert(s)]
        assert len(inserts) == 2
        first_app = min(
            i for i, s in enumerate(body)
            if isinstance(s, (ast.Import, ast.ImportFrom))
            and ast.unparse(s).split()[1].startswith("app.")
        )
        assert max(inserts) < first_app
        all_inserts = [
            n for n in ast.walk(self._tree())
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "sys.path.insert"
        ]
        assert len(all_inserts) == 2

    def test_load_dotenv_after_last_insert(self):
        body = self._tree().body
        last_insert = max(i for i, s in enumerate(body) if self._is_path_insert(s))
        calls = [
            i for i, s in enumerate(body)
            if isinstance(s, ast.Expr) and ast.unparse(s.value) == "load_dotenv()"
        ]
        assert len(calls) == 1 and calls[0] > last_insert

    def test_no_logging(self):
        source = PLAN_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
        } | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert "logging" not in imported
        assert "logger." not in source

    def test_persistence_bound_as_module(self):
        assert plan_cli.persistence is core_persistence
        assert not hasattr(plan_cli, "ThreadRepository")


class TestSubprocess:
    def test_bare_file_dry_run_without_pythonpath(self, directive, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(root)
        proc = subprocess.run(
            [sys.executable, str(PLAN_PATH), "--directive", str(directive), "--build", "demo", "--dry-run"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        assert "[DRY RUN] Project: demo" in proc.stdout
        assert (root / "data" / "demo" / ".ai" / "milestones").is_dir()
