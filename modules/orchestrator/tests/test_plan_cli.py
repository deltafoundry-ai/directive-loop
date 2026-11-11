"""Tests for the planning CLI (``modules/orchestrator/scripts/plan.py``)."""

import ast
import importlib.util
import inspect
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import app.core.persistence as real_persistence
from app.core.persistence import Thread

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
PLAN_PATH = ORCHESTRATOR_MODULE_DIR / "scripts" / "plan.py"

PROJECT_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"


def _load_plan_cli():
    spec = importlib.util.spec_from_file_location("plan_cli_under_test", PLAN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan_cli = _load_plan_cli()


@pytest.fixture(autouse=True)
def framework_root(tmp_path, monkeypatch):
    """Point every plan-CLI test at ``tmp_path`` as the framework root."""
    monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def log_switch():
    """Patch the stderr logging switch so no test leaves a handler behind."""
    with patch("app.core.llm_factory.log_calls_to_stderr") as switch:
        yield switch


@pytest.fixture
def directive(tmp_path):
    path = tmp_path / "directive.md"
    path.write_text("# Directive\nBuild it.\n", encoding="utf-8")
    return path


def _patched_agent():
    agent_cls = MagicMock(name="LSEAgent")
    agent_cls.return_value.execute = AsyncMock(side_effect=lambda state: state)
    return agent_cls


class TestValidation:
    @pytest.mark.parametrize(
        "name",
        ["..", ".", "...", ".hidden", "a..b", "name\n", "a/b", "a\\b", "a b", "a:b", "", "é"],
    )
    def test_project_name_regex_disallowed_patterns(self, name, directive):
        with pytest.raises(ValueError):
            plan_cli.validate_inputs(directive, name)
        assert plan_cli._PROJECT_NAME_RE.match(name) is None

    @pytest.mark.parametrize("name", ["demo", "a.b", "a-b_c", "_x", "-x", "Proj1"])
    def test_project_name_regex_allowed_patterns(self, name, directive):
        plan_cli.validate_inputs(directive, name)
        assert plan_cli._PROJECT_NAME_RE.match(name) is not None

    def test_project_name_regex_canonical_form(self):
        assert plan_cli._PROJECT_NAME_RE.pattern == PROJECT_PATTERN

    def test_validate_inputs_check_order_directive_before_project(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(tmp_path / "missing.md", "..")

    def test_a_directory_is_a_missing_directive(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            plan_cli.validate_inputs(tmp_path, "demo")

    async def test_missing_directive_stderr_and_no_directory(self, tmp_path, capsys):
        missing = str(tmp_path / "nope.md")
        code = await plan_cli.main(["--directive", missing, "--project", "demo"])
        captured = capsys.readouterr()
        assert code == 1
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert captured.out == ""
        assert not (tmp_path / "data" / "demo").exists()

    async def test_invalid_project_name_is_re_raised_through_main(self, directive):
        with pytest.raises(ValueError):
            await plan_cli.main(["--directive", str(directive), "--project", ".."])

    async def test_other_exceptions_print_a_traceback_and_return_one(self, directive, capsys):
        agent_cls = _patched_agent()
        agent_cls.return_value.execute = AsyncMock(side_effect=RuntimeError("boom"))
        with patch("app.core.agents.engineering.LSEAgent", agent_cls):
            code = await plan_cli.main(["--directive", str(directive), "--project", "demo"])
        err = capsys.readouterr().err
        assert code == 1
        assert "Traceback" in err and "RuntimeError: boom" in err

    async def test_validate_precedes_bootstrap_in_the_workflow(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            await plan_cli.run_planning_workflow(tmp_path / "nope.md", "demo")
        assert not (tmp_path / "data").exists()


class TestStructure:
    def test_coroutine_function_properties(self):
        assert inspect.iscoroutinefunction(plan_cli.run_dry_run)
        assert inspect.iscoroutinefunction(plan_cli.run_planning_workflow)
        assert inspect.iscoroutinefunction(plan_cli.main)

    def test_top_level_sys_path_and_dotenv_order(self):
        tree = ast.parse(PLAN_PATH.read_text(encoding="utf-8"))

        def is_call(node, dotted):
            if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
                return False
            return ast.unparse(node.value.func) == dotted

        inserts = [i for i, n in enumerate(tree.body) if is_call(n, "sys.path.insert")]
        assert len(inserts) == 2
        total = sum(
            1
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "sys.path.insert"
        )
        assert total == 2  # none nested inside an `if` or a function
        app_imports = [
            i
            for i, n in enumerate(tree.body)
            if (isinstance(n, ast.Import) and any(a.name.startswith("app") for a in n.names))
            or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app"))
        ]
        assert app_imports and max(inserts) < min(app_imports)
        dotenv = [i for i, n in enumerate(tree.body) if is_call(n, "load_dotenv")]
        assert len(dotenv) == 1 and dotenv[0] > max(inserts)

    def test_persistence_is_bound_as_a_module(self):
        assert plan_cli.persistence is real_persistence
        source = PLAN_PATH.read_text(encoding="utf-8")
        assert "from app.core.persistence import" not in source

    def test_plan_makes_no_logger_calls(self):
        source = PLAN_PATH.read_text(encoding="utf-8")
        assert "import logging" not in source and "logger" not in source


class TestPaths:
    @pytest.mark.parametrize("unset", [True, False])
    def test_path_resolvers_three_tiers(self, unset, monkeypatch, tmp_path):
        if unset:
            monkeypatch.delenv("DELTA_FRAMEWORK_ROOT")
        else:
            monkeypatch.setenv("DELTA_FRAMEWORK_ROOT", "")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == Path("/app/data/threads.db")
        assert plan_cli._resolve_project_path() == Path("/app/data")
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: False)
        assert plan_cli._resolve_db_path() == Path.cwd() / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == Path.cwd() / "data"

    def test_env_root_tier_wins(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plan_cli, "_app_root_exists", lambda: True)
        assert plan_cli._resolve_db_path() == tmp_path / "data" / "threads.db"
        assert plan_cli._resolve_project_path() == tmp_path / "data"

    def test_bootstrap_returns_the_milestones_directory(self, tmp_path):
        result = plan_cli.bootstrap_project_directory("demo")
        assert result == (tmp_path / "data" / "demo" / ".ai" / "milestones").absolute()
        assert result.is_dir()


class TestContextAndState:
    def test_relative_directive_path_converted_to_absolute(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "rel.md").write_text("text", encoding="utf-8")
        context = plan_cli.load_context("demo", "rel.md")
        assert Path(context["directive_path"]).is_absolute()
        assert context["directive_path"] == str(Path.cwd() / "rel.md")
        assert context["directive"] == "text"
        assert context["project_name"] == "demo"
        assert context["project_root"] == (tmp_path / "data" / "demo").absolute()
        assert set(context) == {"project_name", "project_root", "directive", "directive_path"}

    def test_state_initialization_five_keys_and_casing(self, tmp_path):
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
        assert "messages" not in state


class TestWorkflow:
    async def test_does_not_construct_thread_repository(self, directive, tmp_path, capsys, log_switch):
        agent_cls = _patched_agent()
        with patch("app.core.llm_factory.create_llm_client") as client, patch.object(
            plan_cli.persistence, "ThreadRepository"
        ) as repo_cls, patch("app.core.agents.engineering.LSEAgent", agent_cls):
            code = await plan_cli.main(
                ["--directive", str(directive), "--project", "demo", "--dry-run"]
            )
        out = capsys.readouterr().out
        assert code == 0
        repo_cls.assert_not_called()
        agent_cls.assert_not_called()
        client.assert_not_called()
        log_switch.assert_not_called()
        assert out == (
            "[DRY RUN] Project: demo\n"
            f"[DRY RUN] Directive: {directive.absolute()}\n"
        )
        assert "Thread:" not in out
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()

    async def test_call_time_agent_lookup_and_execution(self, directive, capsys, log_switch):
        agent_cls = _patched_agent()
        created = []
        real_repo_cls = real_persistence.ThreadRepository

        class RecordingRepo(real_repo_cls):
            async def create(self, uuid=None):
                thread = await super().create(uuid)
                created.append(thread)
                return thread

        with patch("app.core.agents.engineering.LSEAgent", agent_cls), patch.object(
            plan_cli.persistence, "ThreadRepository", RecordingRepo
        ):
            code = await plan_cli.run_planning_workflow(directive, "demo")
        assert code == 0
        agent_cls.assert_called_once_with()
        execute = agent_cls.return_value.execute
        execute.assert_awaited_once()
        state = execute.await_args.args[0]
        assert len(created) == 1
        assert state["metadata"]["thread"] is created[0]
        assert state["directive"] == "# Directive\nBuild it.\n"
        assert state["metadata"]["directive_path"] == str(directive.absolute())
        log_switch.assert_called_once_with()
        assert capsys.readouterr().out == f"Thread: {created[0].UUID}\n"

    async def test_emitted_uuid_roundtrips_against_persisted_value(
        self, directive, tmp_path, capsys
    ):
        with patch("app.core.agents.engineering.LSEAgent", _patched_agent()):
            assert await plan_cli.run_planning_workflow(directive, "demo") == 0
        out = capsys.readouterr().out
        assert out.startswith("Thread: ") and out.endswith("\n")
        emitted = out[len("Thread: "):-1]
        db_file = tmp_path / "data" / "threads.db"
        assert db_file.is_file()
        assert not (tmp_path / "data" / "demo" / "threads.db").exists()
        repo = real_persistence.ThreadRepository(db_path=str(db_file))
        try:
            found = await repo.read(emitted)
            assert found is not None and found.UUID == emitted
            assert await repo.read(emitted.upper()) is None  # uppercased negative control
            assert await repo.read(Thread().UUID) is None  # inline-Thread() negative control
        finally:
            await repo.close()

    @pytest.mark.parametrize("agent_raises", [False, True])
    async def test_thread_repo_close_called_once_on_success_and_failure(
        self, directive, agent_raises
    ):
        agent_cls = _patched_agent()
        if agent_raises:
            agent_cls.return_value.execute = AsyncMock(side_effect=RuntimeError("agent failed"))
        repo = MagicMock()
        repo.create = AsyncMock(return_value=Thread())
        repo.close = MagicMock(side_effect=lambda: _done())
        repo_cls = MagicMock(return_value=repo)
        with patch.object(plan_cli.persistence, "ThreadRepository", repo_cls), patch(
            "app.core.agents.engineering.LSEAgent", agent_cls
        ):
            if agent_raises:
                with pytest.raises(RuntimeError, match="agent failed"):
                    await plan_cli.run_planning_workflow(directive, "demo")
            else:
                assert await plan_cli.run_planning_workflow(directive, "demo") == 0
        assert repo.close.call_args_list == [call()]
        (kwargs,) = [c.kwargs for c in repo_cls.call_args_list]
        assert Path(kwargs["db_path"]).name == "threads.db"


async def _done():
    return None


class TestBareFile:
    def test_dry_run_subprocess_bare_file(self, directive, tmp_path):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["DELTA_FRAMEWORK_ROOT"] = str(tmp_path)
        result = subprocess.run(
            [
                sys.executable,
                str(PLAN_PATH),
                "--directive",
                str(directive),
                "--project",
                "demo",
                "--dry-run",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert "[DRY RUN] Project: demo" in result.stdout.splitlines()
        assert (tmp_path / "data" / "demo" / ".ai" / "milestones").is_dir()
